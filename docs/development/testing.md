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
| `box` | ❌ Dedicated workflow (`station-box.yml`) | < 15 min total (4 cores, once bundle exists) |
| `vm` | ❌ Dedicated workflow (`station-vm.yml`) | < 30 min target (KVM, once VM images exist; not yet measured) |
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
| `central/<app>/tests/unit/` | `@pytest.mark.unit` |
| `central/<app>/tests/integration/` | `@pytest.mark.integration` |
| `tests/smoke/` | `@pytest.mark.smoke` |
| `tests/integration/` | `@pytest.mark.integration` (multi-service) |
| `tests/system/` | `.system`, `.system_hw_auto`, `.system_hw_manual` |
| `tests/e2e/` | `@pytest.mark.e2e` |
| `tests/box/` | `@pytest.mark.box` |
| `tests/vm/` | `@pytest.mark.vm` |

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
just test-smoke      # Smoke tests (native station services + built fleet server image)
just test-e2e        # End-to-end browser tests (Playwright)
just test-box        # Station-in-a-box tests (Debian 13 + systemd under rootless Podman)
just build-vm        # Build Debian 13 station VM base/slot images and Stage 2 bundle once per content
just test-vm         # Station VM tests offline (QEMU: udev, hot-plug, power cuts, baseline, slot rig)
just build-vm-slots       # Prepare cached A/B slot images, test certs, signed bundles, and 6-partition GPT disk
just test-vm-slots        # Real-image A/B slot rehearsal offline in parallel (2 GiB/guest, up to 4 guests)
just test-vm-slots-faults # Slot fault rehearsal (cases 4, 5, 6, 10, 11; 30-min target, up to 4 guests)
just test            # Quick dev: Unit + Integration
just test-all        # All tests except hardware (Unit+Int+System+Smoke+E2E)
just test-cov-all    # Combined coverage map (Unit+Int+System+Smoke+E2E)
```

### Quality Gates

```bash
just c               # Static checks + selective Boundary Gates (run by pre-commit):
                     #   Lock + Ruff + Type-ignore + Tiers + Release + Workflow Audit + ty
                     #   + Rust Static + Boundary Gates (when Python, units, contracts or web/ changed)
just c --full        # Default gate + Dep Audit + Containerfile Lint
just test            # Dev tests: Unit + Integration + Rust (honours TIERS_BASE; run by pre-push)
just v               # Manual local verification:
                     #   Static gate + Unit + Rust + DB-Integration Tests (Podman / Testcontainers)
just ci              # Full CI pipeline (obeys TIERS_BASE; pass --full to run every stage):
                     #   Lock → Audit → Containerfile → Lint → Tiers → Release → Workflow Audit
                     #   → ty → Rust Static → Web → Unit → Rust Tests → Int → Clear → Build Images
                     #   → Build Recorder → System → Smoke → E2E
just ci-push         # Fast slice: static gate + [tool.tiers].push tiers (obeys TIERS_BASE)
just ci-rest         # Remaining slice: every tier after ci-push (obeys TIERS_BASE)
just push [args...]  # Clean tree → selected `just ci` (via SILVASONIC_HEAVY) → git push → `local-ci`
just attest          # Marking half: clean-tree `just ci` + `local-ci` commit status (no git push)
just attest --dry-run  # Same run, prints the `gh api` call without posting
```

> [!NOTE]
> The versioned Git hooks in `scripts/git-hooks/` (configured via `just install-hooks` / `core.hooksPath`) run `commit-msg` (Conventional Commits), `pre-commit` (`just fix` on staged Python files, `just check` — static checks plus selective boundary gates — and, only when files under `web/` are staged, Biome lint + `svelte-check` via `scripts/web_check.py`), and `pre-push` (skips tag-only `refs/tags/...` and delete-only pushes, refuses immediately if a pushed branch ref is not `HEAD` or a tracked file differs from `HEAD` while allowing untracked files, skips redundant local checks when invoked from `just push` via `SILVASONIC_PUSH_VERIFIED_SHA`, and otherwise runs `just check` followed by `just test` narrowed via `TIERS_BASE=<upstream>` for a single branch ref, while global hooks such as `private-address-guard` still run).

### When to Run What

| Situation              | Command            | What it covers                                  |
| ---------------------- | ------------------ | ----------------------------------------------- |
| Before every commit    | `just c`           | Static checks + selective boundary gates (pre-commit) |
| During development     | `just test`        | Unit + Integration + Rust (honours `TIERS_BASE`) |
| Before every push / PR | `just push`        | Clean-tree selected `just ci`, `git push`, `local-ci` |
| Local DB/Redis check   | `just v`           | Static gate + Unit + Rust + Integration (Podman) |
| Thorough test run      | `just test-all`    | All test suites except hardware                 |
| Verify Full CI         | `just ci --full`   | Full pipeline incl. container builds (ignores `TIERS_BASE`) |
| Mark HEAD without push | `just attest`      | Clean-tree `just ci` + `local-ci` commit status |
| Before release         | `just ci --full`   | All automated gates (see Release Checklist)     |
| Release test audit     | `just test-cov-all`| Combined coverage map for Changed-Path Audit    |
| With USB mic connected | `just test-hw-all` | Real hardware detection + native capture        |

### Work Package Gate (AS-IS)

Headless work packages (`workpack.toml`, `scripts/workpack_gate.sh`) run a clone
gate before blind review using the parent checkout's `.venv` (`ruff`, `ty`,
`pytest`) with the clone's sources first on `PYTHONPATH` and pytest's
`--basetemp` outside the clone. Every commit passes Ruff on changed Python
files, the type-ignore rule, `ty check`, and the repo-wide unit suite invoked
via the environment's `pytest` script (not `python -m pytest`) with arguments
derived from `scripts/test.py` (`cmd_unit`). When the package changed Python
under `packages/` or `services/`, a file under `tests/integration/`, a
migration, or a file under `fixtures/`, the gate also runs the integration
suite (`cmd_integration` from `scripts/test.py`) with the user's Podman socket
(or skips it with one line when no socket exists); `web/`-, `docs/`-, and
`deploy/`-only changes do not run the integration tier. Rust changes run
`cargo fmt`, `clippy`, and `test`, and `web/` changes run the web gate plus the
recorded browser specs via the `pytest` script. Because a work-package clone
builds no container images, the system and smoke tiers never run here; when a
migration or database fixture changed, the gate prints a `gate: not run here:`
block naming the matching tests under `tests/system/` and `tests/smoke/` found
by search.

### Memory and Runtime Cap

Every pytest stage of `just test-*`, `just v` and `just ci` runs in
its own systemd user scope (`scripts/memory_cap.py`): `MemoryMax`
`SILVASONIC_TEST_MEMORY_MAX` (default `8G`, swap off) and `RuntimeMaxSec`
`SILVASONIC_TEST_RUNTIME_MAX_S` (default `3600`). The scope is stopped when
the stage returns, so no worker outlives it; a stage over the cap ends with a
message instead of the whole session being ended by systemd-oomd. The cap is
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

### Temporary Files

When `TMPDIR` is unset and `/tmp` is a `tmpfs`, the project's test scripts (`scripts/common.py`, called by `scripts/test.py`, `scripts/check.py`, and `scripts/ci.py`) direct pytest runs to `/var/tmp/silvasonic-tests-<uid>/` (mode `0700`, refused if owned by another user) while an explicit `TMPDIR` always wins. In `pyproject.toml`, `tmp_path_retention_policy = "failed"` and `tmp_path_retention_count = 1` keep only the `tmp_path` directories of failed tests from the last run.

---

## 4. Writing Tests

### Unit Tests

- Use `unittest.mock` or `pytest-mock` for all external dependencies (DB, Redis, Podman, filesystem).
- No network calls, no containers, no filesystem side-effects.
- Each test should run in < 1 second.

### Architecture Rules

Unit tests in `tests/unit/test_gate_*.py` hold module boundaries that no
single service's tests see, so `just check` (via selective Boundary Gates) and
`just test-unit` / `just ci-push` fail when one is crossed. Each lists
today's deviations by name with the reason; a new deviation is an edit to
that list, visible in review.

| Test | Rule |
|---|---|
| `test_gate_orm_ddl.py` | The SQLAlchemy models of the station and the fleet database describe the tables their migrations build: columns in order, storage type, `NOT NULL`, primary, foreign and unique keys. It builds both databases in memory with the standard library's `sqlite3`, the one database a unit test may open. |
| `test_gate_table_writers.py` | Each table is written only by the modules listed for it (`TABLE_WRITERS`), found statically in the production code: ORM statements, new rows, attribute writes on rows loaded in the same function, raw SQL. The number of raw SQL data statements may only fall. |
| `test_gate_imports.py` | No service imports another, `core` no service, `core.schemas` not `core.database`; the Fleet Agent and Network Helper reach no `core.database`, `sqlalchemy`, `aiosqlite`, or `sqlite3` through any chain of runtime imports (module-level or inside functions); `core.database.pull` and `core.database.analysis_models` are imported by analyzers and `silvasonic.analysis` only; `importlib.import_module`/`__import__` with `silvasonic.*` or unlisted non-literals are rejected; every package declares every third-party module it imports in its own `pyproject.toml`; the Controller imports neither `podman` nor `redis`/`core.redis`; central apps reach only `CENTRAL_ALLOWED_MODULES` (resolving lazy `_HOME` re-exports). Read with `ast`, nothing is imported (plus one fleet startup subprocess check). |
| `test_gate_central.py` | Central applications (`central/<app>/`) ship a `Containerfile` and a Quadlet (`deploy/<app>/*.container`) built from it, are not started or pulled in by any systemd unit/drop-in, and are excluded from station releases; station deployment trees reference no container engine outside ratcheted per-scope legacy conversion allowances. |
| `test_gate_paths.py` | Every call or reference to a resolver of `core/paths.py` or `marker_path` comes from a package listed in `RESOLVER_OWNERSHIP` (separately for readers and writers, but a write is seen only where it stands next to the resolver call; a path handed on through a constructor or a settings field is not followed); hand-built paths, `DEFAULT_*` constants, and path environment variable reads below the station data root outside `core/paths.py` are reported. |

### Integration Tests

- Use the `station_db` fixture (a SQLite file per test process) for the database and `testcontainers` for Redis.
- Do **NOT** rely on the Compose stack — integration tests must be self-contained.
- Use `polyfactory` for generating Pydantic model instances as test data.
- **Native Recorder binary tests:** The Rust Recorder's capture, DSP, FLAC encoding, durability, orphan rescue, journal, and `status.json` behaviour are proven directly by `cargo test --workspace` (unit and integration tests in `crates/silvasonic-recorder`) and by system/smoke tests launching `target/debug/silvasonic-recorder run` with its mock capture source and a synthetic sysfs root via `silvasonic.test_utils.recorder_binary` (ADR-0051).

### System Tests (`@pytest.mark.system`)

- Test the native Controller config-lever / native Recorder pipelines and the remaining containerized Processor / BirdNET / Bats / Fleet / migration pipelines with mocked hardware.
- Each containerized test gets its own **isolated Podman network** (`silvasonic-test-{run_id}`) via the `system_network` fixture.
- Use the `system_db` fixture for the database (a directory mounted into the containers) and `testcontainers` or `podman_run()` for Redis where still exercised.
- Mock `/proc/asound/cards` and sysfs to simulate device detection without hardware.
- Skip gracefully when Podman socket is absent or images aren't built.
- Tests cover: seeding, device scanning, profile matching, native Recorder config reconciliation and scan/DB fault recovery, full Processor/BirdNET/Bats pipelines, database migrations, and Fleet reporting.
- **Fully isolated from production** — no shared network with `just start`.

### Hardware System Tests (`@pytest.mark.system_hw_auto` / `.system_hw_manual`)

- Test device detection pipeline with **real USB microphone hardware**.
- Each test session gets its own **isolated Podman network** (`silvasonic-hw-test-{id}`) via the `hw_redis` fixture.
- Require a USB-Audio device connected (e.g., UltraMic 384K).
- Skip automatically when no USB-Audio device is detected.
- **Fully isolated via container network — but hardware-locked**. **Cannot** run while `just start` is active (ALSA device requires exclusive access).
- **Never** included in CI pipelines — run manually via `just test-hw` or `just test-hw-manual`.

### Smoke Tests (`@pytest.mark.smoke`, AS-IS)

- **Native station smoke (`tests/smoke/test_native_*.py`):** Launches real Stage 2 native processes (`controller`, `processor`, `api`, `birdnet`, `bats`, `fleet-agent`, native Rust `silvasonic-recorder`, and native `caddy` serving `web/build/`) via `NativeStationHarness` on isolated temporary directories and loopback ports — zero Podman, zero Redis, zero root. Verifies `sd_notify` readiness/shutdown, `status.json` heartbeats, SQLite integrity, WAV/FLAC audio & spectrograms, SSE logs via fake `journalctl`, CSV exports, conditional `ETag`/`If-Match` writes, `writes_disabled`, and degraded fleet-agent behaviour when the fleet server is unreachable.
- **Fleet server smoke (`tests/smoke/test_fleet.py`):** Starts the built `localhost/silvasonic_fleet:latest` container in isolation via `testcontainers` (no station network) and verifies `/api/v1/health` on both listeners, the compose `curl` healthcheck, and that the Console build is served on the admin listener only (ADR-0047).
- Must be idempotent — running them multiple times produces the same result.
- Do **NOT** test deep lifecycle behavior — that belongs in `system` or `box` tests.

### E2E Tests (`@pytest.mark.e2e`, AS-IS)

- **`tests/e2e/test_app_recorded.py`:** Builds `web/build/` when missing or stale and runs every recorded desktop and phone Playwright spec (`web/e2e/`, `web/playwright.config.ts`) inside the pinned Playwright browser image offline (`network_mode="none"`).
- **`tests/e2e/test_native_app_on_stack.py`:** Seeds a native station, launches native `silvasonic.api` and native `caddy` serving `web/build/` on ephemeral loopback ports, verifies audio Range/spectrogram/clip/`410 media_unavailable` endpoints through Caddy, and runs `web/e2e-stack/` (`web/playwright.stack.config.ts`) in the pinned Playwright browser image via `network_mode="host"`.
- Needs **no built project container images** (only the pulled Playwright browser image). Traces and screenshots stay in `tmp_path` on failure and are removed on pass.

### Station-in-a-Box Tests (`@pytest.mark.box`, AS-IS)

Exercises the real Stage 2 native release bundle on Debian 13 under systemd (ROADMAP Stage 2b (2), ADR-0056 §6.2) while the container-era `system` tests remain in place. Every case installs, updates or breaks a complete station:

- **Box & helper (`silvasonic.test_utils.station_box`):** Starts isolated rootless Podman containers from the Debian 13 digest pinned in `.github/workflows/stage2-bundle.yml` for the host's architecture (`--platform linux/<arch>`) with systemd as PID 1, Debian's packaged Caddy, `--network=none` (no fixed host ports, no shared state, multiple boxes in parallel), bounded waits (`systemctl is-system-running --wait` with `inotify` for `/run/systemd/private`, `journalctl --follow` with a 0.5 s safety wake, Linux `inotify`, and timeouts on host-side Podman calls), journal collection before removal on failure, and unconditional removal. `just test-box` prepares the architecture-keyed box image, base Stage 2 bundle, and derived test variants once before pytest starts (outside test timeouts), checking that each pinned base image is present locally for the host architecture without pulling automatically; fixtures only locate the prepared artifacts. Set `SILVASONIC_BOX_BUNDLE` to reuse an already-built Stage 2 tarball.
- **Second release without a second build:** Update tests derive a second release tarball from the finished bundle under a new 40-character commit id by retagging `manifest.json`, `release.env`, `venv/pyvenv.cfg`, `venv/bin/*` shebangs, and the same-length embedded release id in `bin/silvasonic-recorder` and `bin/silvasonic-network-helper` without re-running Cargo, `uv`, or `pnpm`.
- **No microphone, said honestly:** The box has no sound device. The tests assert that `silvasonic-recorder@.service` loads, is not wanted or started by `silvasonic.target`, and is never stopped by read-only, idempotent, update, or rollback installer calls. Where the installer's "recording again" check is exercised, a box-only per-instance drop-in fixture (`standin_recorder.py`) stands in — never a switch in product code — and tests assert `ActiveState=active`, `MainPID > 0`, and `recording` status for the active release. Without `--skip-recorder`, tests assert that `accept_station.py` fails strictly the two named no-microphone checks (`recorder`, `api`).
- **Offline stand-in models & kill limits:** Models are never downloaded. Tests exercise `install.py --offline-models --models-cache` with deterministic stand-in files (direct + archive member) and unreachable `https://127.0.0.1:1/` URLs, leaving upstream HTTPS model downloads, large-archive I/O, and live ML inference weights outside this tier (covered by `test_model_assets.py` and the pipeline tests). Likewise, `podman kill --signal=SIGKILL` abruptly kills all processes in the box without discarding host kernel page-cache writes, so missing `fsync`/rename durability against physical power loss stays unproved here.
- **Cases (`tests/box/`):** (a) fresh install into a pre-seeded root and `accept_station.py`, (b) update to a second bundle with active stand-in Recorder, (c) automatic rollback when a service fails after the switch (keeping the stand-in Recorder recording), (d) manual `rollback` (keeping the stand-in Recorder recording), (e) hard container `SIGKILL` + restart during unpack, after the switch, and between a pre-switch migration and the switch, where the station must come back on its own, (f) update across a schema change, rollback (`--restore-database`), and update again over seeded `recordings`/`detections`/`settings` rows for both a synthetic `N -> N+1 -> N -> N+1` upgrade and the real `N-1 -> N -> N-1 -> N` migration built with the product migrator, (g) ADR-0056 P2 transient migration, `/var/lib/silvasonic-install` records, set-aside pruning, hold, and rollback across the record move with a real `v0.9.5` legacy installer update, and (h) ADR-0056 P3 truly empty Debian 13 root (refusing missing `gateway.env` before changing anything, then provisioning UID/GID `450` and directories with only `gateway.env`, verifying `RequiresMountsFor=` and Recorder `critical-chain`), operator-only `station.env` update and rollback preserving existing user UID/GID and directory modes, deviating `station.env` with `silvasonic-network-helper.service` started and restarted without creating anything under `/var/lib/silvasonic` or `/run/silvasonic`, and rollback to the real pre-P3 release (`156a7291`) followed by running its own installer and re-upgrading. Missing or unusable Podman fails the tier instead of silently skipping.
- **Triggering (`just test-box`, `.github/workflows/station-box.yml`):** Path-scoped in `[tool.tiers.paths].box` so only `deploy/native/**`, `scripts/build_release.py`, `scripts/build_venv.py`, SQL migrations, and the box itself select it on pull requests; always runs on `v*` tags and manual dispatch. Not yet a required check.

### Station VM Tests (`@pytest.mark.vm`, AS-IS)

Exercises the real Stage 2 native release bundle on a headless Debian 13 (Trixie) QEMU virtual machine (ROADMAP Stage 2b (3), ADR-0056 §6.1 & §6.3) outside the default CI tiers:

- **Two commands, rootless on host, downloads in build only:** `just build-vm` (`python -m silvasonic.test_utils.station_vm build`) downloads the pinned Debian 13 `generic` cloud image from `packages/test-utils/src/silvasonic/test_utils/station_vm/assets/cloud_image_pins.json` (`generic`, never `genericcloud` whose kernel disables `CONFIG_SOUND`; verified by immutable release URL, SHA-512, and byte size), pulls any missing Stage 2 Podman builder images for the host architecture, names the cloud image, the builder images and every installed Debian package version in its output (not what the bundle build itself fetches), provisions the content-keyed base VM disk (plus the legacy ADR-0056 §6.3 slot disk still expected by `find_prepared_vm_artifacts`, though its GRUB test case was retired below) once per content, and reuses `silvasonic.test_utils.station_box.bundle` to build the Stage 2 release bundle and derived variants. `SILVASONIC_VM_APT_MIRROR=http://<mirror>/debian just build-vm` takes the packages from another mirror of the Debian archive when the default one is slow. `just test-vm` (`scripts/test.py vm`) performs zero downloads (`uv run --offline --no-sync`), boots ephemeral QCOW2 overlays with `-display none`, KVM where `/dev/kvm` exists (TCG fallback otherwise), a runtime-chosen loopback SSH port, and `-nic user,restrict=on`, and fails loudly if QEMU or prepared images are missing.
- **Virtual USB microphone & known signal:** `vm_usb_mic.py` is a USB Audio Class microphone in user space (mono, 16-bit `S16_LE`, 384 kHz), attached to the guest kernel's `vhci_hcd` (`dummy_hcd` has no isochronous transfers and so no USB audio) presenting `config/profiles/ultramic_384_evo.yml`'s USB Vendor/Product ID (`0869:0389`, serial `VM000001`). There is no hand-written Recorder config and no test-only udev rule: the product's own `90-silvasonic-recorder.rules`, `silvasonic-recorder udev-identify`, and Controller `DeviceScanner` / `ProfileMatcher` auto-enroll the microphone, write `/var/lib/silvasonic/config/recorder/0869-0389-VM000001.json`, and start `silvasonic-recorder@0869-0389-VM000001.service`. It carries a 4000 Hz sine wave in real time, and tests decode promoted 384 kHz `.flac` segments under `/var/lib/silvasonic/recorder/ultramic-384-evo-0001/data/raw/` to verify non-silent tone energy. The device exists while `vm-usb-mic.service` runs (never named `silvasonic-*` so product tools do not stop it): stopping and starting that unit is the hot-unplug and re-plug.
- **Cases & power-cut limits (`tests/vm/test_station_vm.py`):** (a) fresh install onto a blank Debian 13 image, Recorder started by product udev and kept configured by the Controller, FLAC segments written with verified tone; (b) virtual USB microphone hot-unplugged and re-plugged while recording; (c) real QEMU `SIGKILL` power cuts mid-segment (snapshotting promoted segments immediately before the cut), during an in-flight schema migration (observed via `migration-journal.json` `intent` while `user_version` is still at base), and between migration and switch (verifying the set-aside `.rollback-*` database at schema `N+1`), all with the Recorder active and checking that every unit and pre-cut promoted segment survive. The power-cut cases boot QEMU with `cache=none` so guest writes bypass the host page cache before `SIGKILL`; a killed QEMU process still does not model the volatile write cache of a real SD card or SSD, so power-loss durability of the physical storage medium itself stays outside what QEMU can prove. Case (d) measures ten boots of kernel-start to Recorder recording (`pipeline.starting` `__MONOTONIC_TIMESTAMP` in journald). Every case starts from a blank Debian 13 on which only `gateway.env` was written; without it the installer refuses and creates nothing (ADR-0056 F11, part of case a).
- **Ten boots, kernel start to recording (case d):** two runs are kept under `docs/development/research/`: `recorder-boot-baseline-pre-p3.json` (before ADR-0056 P3, median 4.75 s, longest 5.33 s) and `recorder-boot-baseline-p3.json` (with it, median 4.02 s, longest 4.32 s). P3's mount dependencies did not delay the Recorder. The two runs had different load on the workstation, so the difference is no gain to count on. Measure again with:
  ```bash
  SILVASONIC_VM_BASELINE_OUT=.tmp/recorder-boot.json just test-vm
  ```
- **Real-image A/B slot rehearsal on the Pi 5 firmware stand-in rig (ADR-0044 §5, `slot_rehearsal.py`, `tests/vm/test_slot_rehearsal.py`):**
  - **Prepare once, run offline in seconds:** `just build-vm-slots` (`python -m silvasonic.test_utils.station_vm build-slots`; pass `--offline` once `.tmp/image-cache` is populated) builds and caches the three content-keyed amd64 slot images (base release A, same-schema release B, higher-schema release B via `scripts/build_image.py`), generates ephemeral runtime-only signing and foreign X.509 certificates (never committed), patches VM variants rootlessly via `debugfs -w` (boot channel behind `/usr/local/sbin/reboot`, `SILVASONIC_SLOT_DT_ROOT=/run/silvasonic-dt` + `SILVASONIC_SLOT_PLATFORM` drop-ins and `confirm` `ExecCondition`, `vm-usb-mic.service`, `/etc/ssh/sshd_config.d/10-vm.conf` enabling only `PermitRootLogin prohibit-password` and `AllowUsers root station` so `HostKey` and `AuthorizedKeysFile` continue to come from the image's `50-silvasonic.conf`, and slot A's `/etc/machine-id`), signs the slot bundles (`scripts/build_slot_bundle.py`) plus unsigned/foreign/tampered negative bundles, seeds `data.img` rootlessly via `mke2fs` + `debugfs -w`, and assembles the 6-partition ADR-0044 §5.2 GPT base disk. `just test-vm-slots` (`scripts/test.py vm-slots`) builds and downloads nothing (`uv run --offline --no-sync`), starts each case on a fast QCOW2 or CoW/sparse overlay, runs under a default systemd `MemoryMax=12G` cap (overridable via `SILVASONIC_TEST_MEMORY_MAX`, with worker count bounded to both host RAM and the active memory cap at 2 GiB guest + 512 MiB overhead per guest, at most 4 guests; override via `SILVASONIC_VM_SLOT_WORKERS`), enforces a per-case timeout and a 900 s wall-clock suite budget (`SILVASONIC_VM_SLOT_MAX_TOTAL_S=0` disables the cap for TCG), saves each failed guest's journal to `guest-journal.log` inside `tmp_path`, and asserts in every running-station case that the virtual USB microphone's Recorder finished a valid FLAC segment after the last boot. Covers ADR-0044 §5.7 Cases 1, 2, 3, 7, 8, and 13 (split into parallel `13a` same-schema and `13b` schema-guard tests, each faulting the Recorder's 120 s check rather than waiting on the 600 s deadline). The first boot of a new device (ADR-0057 §2.10, N1 and N9, `tests/vm/test_slot_first_boot.py`) runs in the same suite. Measured on real images with KVM and four guests at a time, before those two joined: 404 s in total (Case 1 = 90 s, 2 = 105 s, 3 = 169 s, 7 = 157 s, 8 = 169 s, 13a = 287 s, 13b = 232 s); with them 604 s.
  - **A written disk (`tests/vm/test_provision_write_vm.py`, part of `just test-vm-slots`):** `provision.py write` fills a blank sparse disk, which then passes its first boot on slot A, confirms slot B in one trial, lets the batch file's operator in and records (ADR-0057 §2.6).
  - **The network helper against a live NetworkManager (`tests/vm/test_network_helper_vm.py`, part of `just test-vm-slots`):** the image's own unit runs the shipped Rust binary by default, the checkout's Python helper when `SILVASONIC_NETWORK_HELPER_BIN=python` (with Python's `96M`/`128M` limits), or another compiled binary when `SILVASONIC_NETWORK_HELPER_BIN=<path>`, verifying `/proc/<MainPID>/exe` after startup. `mac80211_hwsim` simulates four radios: the station's and three access points, one of them without a router. Five cases: joining and switching with a wrong and a right password; no router; a new password that changes nothing else; the way back to a network edited while in use; a killed helper. The stand-in of the black-box suite learns from here: what a live NetworkManager does differently goes into `_nm_standin.py` with a test.
  - **Real-image A/B slot fault rehearsal (`vm-slots-faults`, `tests/vm/test_slot_rehearsal_faults.py`, `just test-vm-slots-faults`):** Dedicated stage running offline against the same artifacts prepared by `just build-vm-slots` under the same `MemoryMax=12G` cap and worker limit (up to four 2 GiB guests in parallel), reusing content-keyed session checkpoints (`getbasetemp()` without xdist; `getbasetemp().parent` across sibling xdist workers within one run), enforcing per-case timeouts, leaving `guest-journal.log` in `tmp_path` on failure, and asserting a 30-minute (1800 s) wall-clock target (1562 s with four guests on the workstation, 2026-12-24; `SILVASONIC_VM_SLOT_FAULTS_MAX_TOTAL_S=0` disables the cap for TCG). Where ten-minute or one-hour timers would otherwise stall the stage, tests scale them down strictly via guest-only drop-ins (never in product files), while `test_case_06c_real_600s_deadline_timer` proves the single unscaled real 600 s deadline. Every case and sub-case that ends in a running station proves the virtual USB microphone's current-boot Recorder run (`run_id` + `status.json` `state=recording` & `segments_promoted >= 1` + journal entry) finished a valid promoted `.flac` file (never `*.part.flac` or a shutdown file from the previous boot):
    - **Case 4** (`test_case_04a_*` through `04i_*`, with step 3 split into `04b1` and `04b2`): QEMU `SIGKILL` power cuts (`cache=none`) at every write point of ADR-0044 §5.4 steps 2–10 (`ALL_WRITE_KILL_POINTS`, step 7, and all nine `GUARD_WRITE_KILL_POINTS`) split across ten parallel tests (at most five cuts per test) via a trial-only guest kill hook that modifies no product file, reports by writing its marker to `/dev/ttyS0` every second until the cut (the units' own output stays the journal: the login prompt hangs that terminal up, and a unit that prints there fails), and `exec`s `/usr/local/sbin/silvasonic-slot` verbatim on retries (`04g`/`04h`/`04i` arm and disarm on the read-only root partition so the guest kernel replays `data`'s own dirty ext4 journal on every recovery boot), verifying the post-cut slot, Recorder continuity, and retry convergence, plus the step-2-skipped control proving clean post-Step-4 `root-b` (`boot_sha256` + `e2fsck -fn`) changes hash after the cut while `activate` still arms it.
    - **Case 5** (`test_case_05a_*`, `05b_*`, `05c_*`): ADR-0056 §6.3 on the slots — trial never reaches target (migration hung before `silvasonic.target`, ended by scaled 45 s deadline timer, no migration ran, recover does nothing), acceptance fails after migration (backup restored, one new set-aside DB at schema `N+1`), power cuts in the migration (both at `journal.intent.after_write` and `migrate.after_commit`), and missing pre-migration backup (recover exits 14 with structured `recover.backup_invalid` reason in journal, all five DB clients stay down, Recorder keeps recording, plus a journal-removed control on the same post-trial disk proving exit 10 is distinguished from exit 14), plus ADR-0056 §6.3's "in every case" invariants (recordings before, during, and after preserved on `data` with reboot-only cross-run gaps `<= 60 s` and an explicit trial `run_id` required wherever the trial reaches user space, same `station` login and station identifier across slots, and each slot's own models verified against `/var/lib/silvasonic/models`), and both controls (recover unit removed; journal write removed) exercised on both the acceptance-failed and `migrate.after_commit` post-cut disks.
    - **Case 6** (`test_case_06a_*`, `06b_*`, `06c_*`): Every row of ADR-0044 §5.5's second table (pinned to the ADR's exact row count and names by `tests/unit/test_slot_rehearsal_faults_tier.py`; row 1 exercises the rig's `kernel_watchdog_timeout=15` host stand-in bounded near 15 s; row 2 covers both `watchdog.open_timeout` without `panic=10` and initramfs give-up with `panic=10` kept; row 4 verifies the Recorder recorded during the failed-migration trial; row 7 bounds `RuntimeWatchdogSec=60s` near 60 s), including the single unscaled 600 s deadline proof, plus all three controls (image watchdog lines removed while keeping the VM hardware watchdog attached and waiting past row 7's 95 s upper bound + 15 s margin, and scaled `D=30 s < O=90 s` baseline / deadline-masked / both-masked timer triad).
    - **Case 10 + F4** (`test_case_10a_*`, `10b_*`): `systemctl show` verification (with `shlex`-unquoted escaped mount names) on both slot A and confirmed slot B that `data.mount` and every bind from `persistence.tsv` are `Wants` (not `Requires`) and ordered `Before=local-fs.target`; late `data` mount (delayed via a `WantedBy=sysinit.target` test unit without altering `data.mount`'s dependencies) exceeding a scaled second limit with both `data.mount` ready time and dependent unit start times parsed strictly from journald monotonic timestamps (no `systemctl show` fallback); Finding F4 slow-`data` + silent-Recorder measurement strictly parsed from journald without fallback values against the 600 s deadline (persisted to `.tmp/vm-baselines/slot-case10-f4.json` / `SILVASONIC_VM_F4_OUT` and shown in the `-rfEP` summary); never-ending `data` check ended by scaled outer timer (30 s baseline); missing `data` device (30 s timeout, boot continues without starting Caddy/DB clients or recording/writing elsewhere, trial ends in old slot); plus all four controls (only `RequiresMountsFor=` stripped from Caddy's drop-ins, `nofail` removed -> emergency shell observed on `/dev/ttyS0`, `x-systemd.before=` removed from `/data` and its `/data`-backed binds -> `local-fs.target` finishes before `data.mount`, and outer timer then outer service given `DefaultDependencies=yes` surviving strictly past the same-scale 30 s baseline + margin).
    - **Case 11** (`test_case_11_*`): Ten reboots of a confirmed slot measuring kernel-start to Recorder's first sample and sample-accurate last-to-first-sample reboot gap from the Recorder's segment journal (`SILVASONIC_VM_CASE11_MAX_BOOT_S` / `SILVASONIC_VM_CASE11_MAX_GAP_S` limits, defaults 15 s / 20 s: the slowest of ten boots took 6.3 s and 7.9 s with four guests at a time), walking `systemctl list-dependencies --before/--after` in the guest to confirm no switcher unit is in the Recorder's start chain, plus the guard-before-Recorder control.
  - **Retired GRUB attempt-counter case (ADR-0056 §6.3):** `tests/vm/test_station_vm.py::test_slot_rig_root_a_root_b_and_unconfirmed_fallback` was removed in AB3b because `tests/vm/test_slot_rehearsal.py::test_case_03_signed_local_update_and_schema_migration` (with its no-commit control) and `test_case_02_persistence_across_slot_switch` prove slot switching, shared data persistence, confirmation, and unconfirmed fallback with the real read-only image and switcher.
  - **Host-side Pi 5 firmware stand-in rig (`disk_io.py`, `firmware.py`, `firmware_vm.py`, `legacy_station.py`, `trivial_slots.py`, `tests/vm/test_firmware_slot_rig.py`):** Runs outside the guest before every QEMU start and models the Raspberry Pi 5 bootloader's actual rules from ADR-0044 §5 — direct MBR/GPT parsing from the disk image, `autoboot.txt` read from partition 1 only (`[all]` / `[tryboot]`, 512-byte cap, partition walk with configurable preferred partition on missing/unreadable/garbage/truncated files, reading `tryboot.txt` on trial boots without a valid `autoboot.txt`, and configurable `halt` (default) or `walk` outcome when a named partition is missing or unbootable), `config.txt` `[boot_partition=N]` selection of `cmdline-a.txt`/`cmdline-b.txt`, one-shot `reboot '0 tryboot'` over `virtio-serial` `org.silvasonic.bootctl` cleared before launch (plain reboot, poweroff, panic, watchdog, and `SIGKILL` all return to `[all]`), big-endian 32-bit `partition`/`tryboot` files (real FDT on `arm64`; on `amd64`, a prepended initramfs CPIO overlay activated via `rdinit=/.silvasonic-dt/init` populating `/run/silvasonic-dt/chosen/bootloader/`), QEMU's `pc` machine (no extra `iTCO` chipset watchdog) with a single `i6300esb` hardware watchdog (`-action watchdog=poweroff`) plus a host `watchdog.open_timeout` + `kernel_watchdog_timeout` timer disarmed without SSH by a transient initramfs-installed unit under `/run/systemd/system/` watching `/sys/class/watchdog/*/state` and notifying `org.silvasonic.bootctl`, `-action panic=none` so `panic=` on the command line is exercised, SSH-observed `SIGKILL` power cuts (where the guest blocks after its marker for deterministic cut points) with rootless FAT/ext4/sparse-sector-diff inspection, and the 1 TiB sparse MBR guest shaped like today's station. Shows the exact one-shot `tryboot`, watchdog/panic fallback, in-place `autoboot.txt` commit, and legacy-station conversion environment that the GRUB attempt-counter rig did not model.
  - **Conversion rehearsal, steps 6 to 12 (`convert_rehearsal.py`):** The Steps 6–12 conversion rehearsal (`tests/vm/test_convert_steps_6_to_11.py`, carrying its own multi-step timeout marker) requires three environment variables pointing at the signed slot bundle, PEM keyring, and post-Step-5 GPT raw disk snapshot: `SILVASONIC_VM_SLOT_BUNDLE`, `SILVASONIC_VM_SLOT_KEYRING`, and `SILVASONIC_VM_POST_STEP5_DISK`. Nothing in the repository builds that disk, so the rehearsal is no part of `just test-vm`; it runs by its path (`uv run pytest -m vm tests/vm/test_convert_steps_6_to_11.py`).
- **Triggering (`.github/workflows/station-vm.yml`):** Dedicated non-required workflow kept off pull requests until its first green run: triggers on `v*` release tags and manual `workflow_dispatch` only, uploading `recorder-boot-baseline.json` as an artifact.

---

## 5. "Vertrauensanker" End-to-End Tests

To guarantee that the entire cross-container data pipeline remains unbroken from ingestion to deep-learning inference, the CI suite includes explicit "Vertrauensanker" (trust anchor) System Tests. These tests bypass unit-level mocking to confirm that real audio translates to real SQL insertions:

1. **`test_birdnet_full_pipeline.py` (Marker: `.system`)**:
   Runs automatically in the CI pipeline. It boots the `database` and `redis` containers, launches the native `silvasonic-recorder` binary with a deterministic mock capture source (`SILVASONIC_RECORDER_TEST_MOCK_SOURCE=1`) driven by a Controller-format config file, and runs the `processor` and `birdnet` containers sequentially. It verifies the complete data flow: FLAC segment creation, database indexation, BirdNET ML inference, label thresholding, and clip generation.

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

| Stage Name          | Critical | Description                                      |
| ------------------- | -------- | ------------------------------------------------ |
| Lock-File Check     | No       | `uv lock --check`                                |
| Dep Audit           | No       | `pip-audit` (skipped by default in dev)          |
| Containerfile Lint  | No       | Hadolint, ansible-lint, Compose files, Caddyfiles |
| Ruff Lint           | Yes      | Linting + formatting                             |
| Type-ignore Syntax  | Yes      | No `# type: ignore`; ty's is `# ty: ignore[rule]` |
| Test Tiers          | Yes      | One tier marker per test, in its directory (§2)  |
| Release Consistency | Yes      | Version, ROADMAP, README, milestone statuses     |
| Workflow Audit      | Yes      | `zizmor --offline --quiet .github/`              |
| ty                  | Yes      | Static type checking (`[tool.ty]`)               |
| Rust Static         | Yes      | `cargo fmt --check` + `cargo clippy`             |
| Web Gate            | Yes      | `pnpm run gate` in `web/` (Station app)          |
| Unit Tests          | Yes      | `@pytest.mark.unit` (parallel)                   |
| Rust Tests          | Yes      | `cargo test --workspace`                         |
| Build Network Helper | Yes     | `cargo build` native `silvasonic-network-helper` |
| Integration Tests   | Yes      | `@pytest.mark.integration` (testcontainers)      |
| Clear               | Always   | Clean workspace                                  |
| Build Images        | Always   | `just build`                                     |
| Build Recorder      | Yes      | `cargo build` native `silvasonic-recorder`       |
| System Tests        | Yes      | `@pytest.mark.system` (native binary + Podman)   |
| Smoke Tests         | Yes      | `@pytest.mark.smoke` (native station + fleet container) |
| E2E Tests           | Yes      | `@pytest.mark.e2e` (Playwright)                  |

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
`just c` runs only the fast web boundary test (`web/src/lib/boundaries.test.ts`)
inside `Boundary Gates` when `web/` changed (and honours `SILVASONIC_WEB_GATE=skip`);
neither `just c` nor `just v` runs the full `pnpm run gate` Web Gate.

**Build Images** labels every image it builds with a build ID of this run
(`SILVASONIC_BUILD_ID`, label `org.silvasonic.build`) and removes the
unnamed images earlier runs left behind (only those with the label). CI builds
only the images that active test tiers still use: it omits `gateway` (no test
tier starts `silvasonic_gateway` any more; native Caddy + `web/build/`
replaced it in `smoke` and `e2e`), builds `controller`, `database-migrate`,
`processor`, `api`, `fleet-agent`, `birdnet`, `bats`, and `fleet` when
`system` or `images` is selected, and builds only `fleet` when only `smoke`
needs a built image (such as a `web/**`-only change). What the System and
Smoke Tests then check:

- **Fail** before their first test: an image this build made is missing or
  carries another build's ID.
- **Skip**, with the image's name and its build in the reason: an image a
  test starts that this build did not make, such as an optional profile
  service when it is off.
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

**Native Recorder Tests** run in the Rust gate (`cargo fmt --check`,
`cargo clippy -- -D warnings`, `cargo test --workspace`) and in the System
and Smoke suites using `target/debug/silvasonic-recorder` via the shared
`silvasonic.test_utils.recorder_binary` harness (replacing the retired
container Recorder Image Tests stage).

**E2E Tests** (`tests/e2e/`) runs two suites inside the pinned Playwright
browser container (pulled, not built; `tests/e2e/_browser.py`) without any
built project container images or Redis:

- `test_app_recorded.py` refreshes `web/build/` when stale and runs every
  recorded desktop and phone spec (`web/e2e/`) offline (`network_mode="none"`).
- `test_native_app_on_stack.py` seeds a temporary SQLite station and
  workspace, starts native `silvasonic.api` and native `caddy` (serving
  `web/build/`) on ephemeral `127.0.0.1` ports via `NativeStationHarness`,
  verifies the seeded endpoints through Caddy, and runs `web/e2e-stack/` in
  the Playwright container via `network_mode="host"`. When Playwright exits
  non-zero, its 480 s wait raises, or a host-side HTTP check fails before the
  browser starts, the failure text carries `NativeStationHarness.format_logs()`
  (and any partial Playwright container logs) while keeping traces in
  `tmp_path`.

### Path-Based Tiers (`[tool.tiers]` in `pyproject.toml`, AS-IS)

Silvasonic uses a **safe-by-construction** tier table in `[tool.tiers]` and
`[tool.tiers.paths]` (`pyproject.toml`, resolved by `scripts/tiers.py`) using
strictly the template's binding vocabulary (`push`, `paths.<tier>`, and
`paths.none`):

- **Default: every changed path selects every tier and stage.** By project
  ruling, only docs-only and web-only changes narrow here; services, packages,
  Rust crates, deploy units, contracts, scripts, tests, config, workflows, root
  manifests, and any newly added file stay unnamed in `[tool.tiers.paths]` and
  therefore run every tier (attested locally via `just push` or in full on
  GitHub). Further narrowing belongs to a later package backed by measurements
  and automated dependency guards.
- **`[tool.tiers].push = ["unit"]`**: always-on tier executed after the static
  gate on every pull request, every push to `main`, `just ci` / `just ci-push`,
  and the `pre-push` hook (`just test`), **never narrowed away** regardless of
  changed paths (docs and tests feed the unit suite directly).
- **Only three narrowings exist**, each proved against the live tree by unit
  tests in `tests/unit/test_scripts_tiers.py`:
  1. **Docs-only (`docs/**` and `**/*.md` in `none`)** — selects `unit` only
     (static gate + always-on unit tests + `mkdocs build --strict`, skipping
     containers, Rust, web, and PR bundle jobs; because `unit` is always on,
     docs-only PRs take ~9 min on GitHub rather than the earlier static-only
     ~2–3 min check). Files under `docs/` or `*.md` that a
     non-unit tier, Rust test, or Containerfile reads (`docs/api/*.yaml`,
     `docs/api/*.yml`, `deploy/native/README.md`,
     `services/bats/models/ATTRIBUTION.md`,
     `services/bats/src/silvasonic/bats/golden/README.md`) are listed across
     all eight active tier keys so they keep selecting **every** tier.
  2. **Web-only (`web/**` in `web`, `smoke`, and `e2e`)** — selects `unit`,
     `web`, `smoke`, and `e2e` only (`smoke` verifies the Console in `fleet`
     and native `web/build`, triggering `Build Images` for `fleet` only; `e2e`
     uses native API/Caddy plus the pulled Playwright image and needs no built
     project image, while `integration`, `system`, the `rust` job, PR
     `release`, and `venv-proof` are skipped). Files under `web/` read
     outside `web/` and `tests/e2e/` (the generated API types
     `web/src/lib/api/schema.d.ts` and `web/src/lib/api/fleet-schema.d.ts`,
     plus `web/scripts/e2e-container.mjs`) are listed across all eight active
     tier keys so they keep selecting **every** tier.
  3. **`push` to `main` always runs `release`** (enforced in
     `scripts/ci_tier.py`) so every green `main` commit uploads commit-pinned
     tarballs for `scripts/fetch_release.py`, even after a docs-only or
     web-only merge.
- **Fail-closed fallbacks:** an empty or all-zero `TIERS_BASE`, an unreadable
  base commit, an empty diff, `--full`, a tag ref (`refs/tags/...`), or a local
  Git tag pointing at `HEAD` (when `GITHUB_REF` is unset) selects **every** tier.

`scripts/ci.py` (`just ci`, `just ci-push`, `just ci-rest`) obeys `TIERS_BASE`:
the Python, YAML, workflow, and Containerfile static stages of `check --full`
always run (while `Rust Static` follows the `rust` tier), every omitted tier
stage prints one line (`skipped (no changed path needs it)`),
`Build Network Helper` runs only when `integration` is selected,
`Build Images` runs only when a selected stage needs images (`images`, `system`,
or `smoke` — building only `fleet` when `system` and `images` are not selected),
and `Build Recorder` runs only when `system` or `smoke` is
selected. Inspect what a diff selects at any time with:

```bash
python3 scripts/tiers.py --base origin/main
```

### GitHub Actions Two-Job Pipeline (AS-IS)

In `.github/workflows/ci.yml`, one planning job (`plan`, running
`scripts/ci_tier.py`) inspects the diff from `TIERS_BASE` and (for pull requests
whose changed paths need full-job tiers) the head commit's `local-ci` status,
then emits shared outputs for every downstream job:

- **`fast` (`Fast gate`, `timeout-minutes: 25`)** — runs on every event: static
  gate + always-on `[tool.tiers].push` (`unit`, via `just ci-push`, ~9.5 min on
  GitHub's `ubuntu-24.04` runner), plus `mkdocs build --strict` when
  documentation changed. Installs `podman-compose` for compose unit tests, with
  no Podman daemon, container builds, Rust toolchain, or Playwright image.
- **`ci` (`Full Pipeline (ci)`, required check)** — runs `just ci-rest` with
  `TIERS_BASE` and `SILVASONIC_REQUIRE_NATIVE_TOOLS=1` (installing native
  `caddy` for native smoke/E2E, Rust/audio tools plus pinned BSG-BAT weights
  via `scripts/model_assets.py` when `need_recorder == 'true'`, and
  Node/pnpm, `web/build/`, and Playwright when `need_e2e == 'true'`, so no
  native smoke or E2E test can skip silently). Skipped at job level
  only when both `plan` and `fast` succeeded and `run_full != 'true'`
  (`local-ci=success` on the PR head or no full-job tier selected). Whenever
  `plan` or `fast` ends in any non-`success` state (`failure`, `cancelled`, or
  `skipped`), `ci` enters its fail-closed guard step and exits `1` so the
  required check blocks merge even before `Fast gate` is required by the
  ruleset.
- **`web` (`Station app (web gate)`, required check)** — skipped at job level
  only when `plan` succeeded and `run_web != 'true'`; whenever `plan` does not
  succeed (`failure`, `cancelled`, or `skipped`), `web` enters its fail-closed
  guard step and exits `1` so a failed or timed-out `plan` never leaves this
  required check green.
- **`rust`**, **`release`**, **`venv-proof`** — job-level skip unless
  `run_rust == 'true'` (for `rust`) or `run_release` / `run_venv_proof == 'true'`
  (for `bundle`, plus `release` always runs on `push` to `main` so every green
  `main` commit has a tarball for `scripts/fetch_release.py`). Thus on pull
  requests a docs-only change runs only `fast`, a web-only change runs `fast`,
  `web`, and the `smoke`+`e2e` slice of `ci` (skipping the `rust` matrix,
  `release`, `venv-proof`, integration, and system suites — and skipping `ci`
  altogether with `local-ci`), and every other change runs every job (attested
  locally via `just push` or in full on GitHub).

| Event | `TIERS_BASE` | Jobs run |
| --- | --- | --- |
| `workflow_dispatch`, push of tag `v*` | *(empty — full run)* | `plan`, `fast`, `ci`, `web`, `rust`, `release`, `venv-proof` (ignores `local-ci`) |
| `pull_request` | `pull_request.base.sha` | `plan`, `fast`, plus only the jobs selected by `[tool.tiers.paths]`; `ci` is also skipped when `local-ci=success` |
| `push` to `main` | `github.event.before` | `plan`, `fast`, `release` (always, for rollouts), plus only the other jobs selected by `[tool.tiers.paths]` (`local-ci` is never used to skip on `main`) |

The nightly `schedule` trigger was retired. Previously it covered three things:
catching integration/system/E2E clashes between locally attested PR heads and
newer commits on `main` (because pushes to `main` ran only the old `fast` tier),
providing a periodic full run on a neutral runner, and running `Dep Audit`
(`pip-audit`) daily even against an unchanged `uv.lock`. Now every push to
`main` runs the tiers its diff selects directly on GitHub's runners, `Dep Audit`
runs whenever `Full Pipeline (ci)` executes, and release tags (`v*`) plus
manual `workflow_dispatch` are the complete runs.

#### Local Push & Attestation (`just push` and `just attest`)

Use `just push [git-push-args...]` (`scripts/attest.py --push`) as the single
command to verify, push, and mark `HEAD`:

1. Refuses any working tree with uncommitted or untracked-unignored changes,
   as well as flags or refspecs (`--delete`, `--all`, `--mirror`, `--tags`,
   `:branch`, or `<other>:<target>`) that would push or delete anything other
   than `HEAD`.
2. Records `HEAD`, resolves `owner/repo` from the target Git remote, and
   computes `TIERS_BASE` strictly from the merge-base with `<remote>/main`
   (ignoring any inherited `TIERS_BASE` in the environment so a narrowed run
   cannot under-verify a PR before posting `local-ci`; runs full CI if no
   merge-base is available).
3. Runs `scripts/ci.py` for the selected tiers on `HEAD`, wrapping it with
   `SILVASONIC_HEAVY` only when that environment variable is explicitly set and
   points to a user-owned, non-world-writable executable (no default path is
   assumed).
4. Only when the pipeline exits `0`, `HEAD` did not move, and the working tree
   is still clean, runs `git push [args...]` (exporting
   `SILVASONIC_PUSH_VERIFIED_SHA` so `scripts/git-hooks/pre-push` does not
   repeat the local test run while global hooks such as `private-address-guard`
   still run).
5. Only after `git push` exits `0`, posts the commit status `local-ci=success`
   for `HEAD` via `gh api` (`repos/{owner}/{repo}/statuses/{sha}`) with a
   clean duration description (naming `selected tiers` + base SHA when narrowed,
   or `full pipeline` when run without a base; free of host name, user name, or
   local paths).

`just attest` stays as the marking half without running `git push` (for cases
where `HEAD` was already pushed). Both support `--dry-run`.

#### Trust Model & Neutral Proof

- **Why `local-ci` is trustworthy for fork PRs:** GitHub commit statuses can
  only be created by an account with write access to this repository, so a fork
  pull request cannot forge `local-ci` (no file in the tree, label, or PR text
  is consulted). Only job `plan` holds `statuses: read`. The newest `local-ci`
  status by timestamp (tie-broken by status ID, failing closed on ties without
  IDs) decides, so a later `failure`, `error`, or `pending` withdraws an earlier
  `success`; any API error or malformed payload fails closed to running `ci`.
  As in every `pull_request` run, `.github/workflows/ci.yml`, `pyproject.toml`,
  `scripts/tiers.py`, `scripts/ci_tier.py`, and the tests come from the PR merge
  commit, so review must inspect edits to `.github/`, `pyproject.toml`, and
  `scripts/`.
- **Neutral proof on GitHub:** `local-ci` skips only the `ci` job on pull
  requests; `fast`, `web`, `rust`, `release`, and `venv-proof` still run on
  GitHub whenever the change touches their paths, pushes to `main` never skip
  `ci` via `local-ci`, and `v*` tags plus `workflow_dispatch` always run the
  entire workflow.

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

---

## 8. Naming Conventions

| Element | Convention | Example |
| --- | --- | --- |
| Test file | `test_<module>.py` | `test_native_reconciler.py` |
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
| `smoke` | Native processes + `fleet` container | Loopback + isolated tmpfs | Mocked |
| `e2e` | Native API/Caddy + Playwright container | Loopback (`host`) / `none` | Mocked |
| `system` | Podman CLI | `silvasonic-test-{run_id}` (per test) | Mocked |
| `system_hw_auto` | Podman CLI | `silvasonic-hw-test-{session_id}` (per session) | **Locked (Exclusive)** |
| `system_hw_manual` | Podman CLI | `silvasonic-hw-test-{session_id}` (per session) | **Locked (Exclusive)** |
| `just start` | Compose | `silvasonic-net` (fixed) | **Locked (Exclusive)** |

### Key Fixtures & Mechanisms

- `system_network` fixture — creates per-test Podman network, prevents DNS alias collisions between parallel system tests.
- `hw_redis` fixture — creates per-session Podman network for hardware tests.
- `TEST_RUN_ID` (UUID per session) / `run_id` (UUID per test) — prevent container name collisions.
- Owner label `io.silvasonic.owner=controller-test-<ID>` prevents `just stop` from removing test containers.
- `podman_run(network=...)` requires the network parameter (compile-time guarantee).
- The Controller's integration tests get their workspace (`SILVASONIC_DATA_ROOT`, `SILVASONIC_RECORDER_CONFIG_DIR`) and runtime directory (`SILVASONIC_RUNTIME_PATH`) under `tmp_path` from autouse fixtures in `services/controller/tests/integration/conftest.py`.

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

### Logging Isolation & Order Diagnostics

Production entry points (`configure_logging()`, `configure_uvicorn_logging()`, `ServiceContext`) mutate process-global `structlog` and stdlib logging state and pass `cache_logger_on_first_use=True`. The plugin `silvasonic.test_utils.logging_isolation`, loaded by the root `conftest.py`, isolates tests on shared xdist workers:

- **One session-wide processors list & no cross-test caching:** at `pytest_configure`, it installs a single session-wide `structlog` processors list and mutates it in place on every `structlog.configure()` and `structlog.reset_defaults()` call (while forcing `cache_logger_on_first_use=False` and pinning `_Configuration.cache_logger_on_first_use` to `False`). Because `structlog.testing.capture_logs()` mutates the current processors list in place, every logger bound anywhere in the session—including long-lived `lru_cache`d singletons—sees later captures. Production's `cache_logger_on_first_use=True` request is verified by `packages/core/tests/unit/test_logging.py`.
- **Per-test reset & tripwires:** an autouse fixture restores `structlog` defaults in place and resets `contextvars` and stdlib loggers around each test; `pytest_runtest_call` checks that logging state is clean at call entry; and a capture-block guard fails loudly (naming the thread, active test, and stack) if any thread replaces or overwrites processors during an active `capture_logs()` block.
- **Order-debugging CLI options:**
  - `--record-worker-order` (or `SILVASONIC_RECORD_WORKER_ORDER=1`) writes each xdist worker's executed nodeids in order to `<root-basetemp>/worker_order_<worker>.txt` (`main` without xdist) for single-process replay and bisection.
  - `--shuffle-seed <int>` deterministically shuffles collected test items via `random.Random(seed).shuffle(items)` for order-independence sweeps without an external plugin.

---

## See Also

- [`scripts/test.py`](https://github.com/kyellsen/silvasonic/blob/main/scripts/test.py) — Single source of truth for test commands and worker counts
- [AGENTS.md §6](https://github.com/kyellsen/silvasonic/blob/main/AGENTS.md) — Testing core rules (markers, directory structure)
- [AGENTS.md §5](https://github.com/kyellsen/silvasonic/blob/main/AGENTS.md) — Approved test libraries
- [Release Checklist](release_checklist.md) — Quality gates per release type
