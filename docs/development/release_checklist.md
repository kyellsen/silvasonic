# Release Checklist

> **Status:** Normative (Mandatory) · **Scope:** Release Tagging & Quality Gates

Step-by-step guide for tagging a new Silvasonic release.

A release closes the milestone in progress ([ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)). It is cut on `dev`, reaches `main` through the auto-merge workflow, and gets its final tag only after it has run on a station.

## 0. Release Type & Quality Gates

Every version bump **must** be classified as one of two types. The quality gates
differ accordingly.

### Feature Release (Minor or Major: `X.Y.0`)

Adds new functionality, changes behavior, or introduces new services. **All** of
the following are **mandatory** before tagging:

- [ ] **Changed-Path Test Audit** — Every new or modified code path has been explicitly reviewed and mapped to the appropriate verification tier (Unit for isolated logic, Integration for DB/Redis/service contracts, System for lifecycle/hardware). If no direct test is added, the reason must be stated explicitly.
- [ ] **No New Test Anti-Patterns in Changed Scope** — Tests added or modified for this release have been reviewed against `testing.md`. Mock-heavy verification, call-chain mirroring, and coverage-driven bloat were not introduced in the changed scope. Existing legacy anti-patterns outside the release scope were documented but do not require unrelated refactoring before release.
- [ ] **Critical Path Verification** — All new or changed state transitions, database queries, failure recovery paths, and hardware interactions are explicitly guarded by appropriate tests. Boilerplate or framework glue may remain indirectly tested only if it has no meaningful standalone contract and the relevant behavior is covered at a higher tier.
- [ ] **Smoke Tests** — Every service included in the release has a passing smoke test (`@pytest.mark.smoke`)
- [ ] **`just ci` passes** — Full CI pipeline (lint, type-check, all test tiers, container build, compose validation) runs cleanly
- [ ] **Station Run** — The release candidate has run on a station (§4)
- [ ] **Hardware Tests** _(recommended)_ — If USB microphone hardware is available, run `just test-hw-all` (`@pytest.mark.system_hw_auto` and `.system_hw_manual`). These tests validate real device detection, profile matching, and container spawning with physical hardware. Not mandatory, but strongly recommended before any release that touches device detection or Recorder spawning.

> [!CAUTION]
> A Feature Release **MUST NOT** be tagged if any of the above gates fails.
> Fix all issues first, then re-run `just ci` until clean.

A gate that a release passes only in part is named in the release notes of its milestone document, with what is missing; it is not ticked silently.

### Patch Release (Bug-Fix / Stabilization: `X.Y.Z` where `Z > 0`)

Bug fixes only. Pre-v1.0.0, internal behavior changes or architecture refactorings that enforce system stability and core directives (like data integrity) without introducing new user-facing features are permitted to maintain a clean baseline.

- [ ] **`just ci` passes**
- [ ] **Regression test** for the fixed bug (recommended, ideally mandatory)
- [ ] **Station Run** — The release candidate has run on a station (§4)

---

## 1. Set Version

Silvasonic has **one** central version file. All sub-packages (Controller, Recorder) derive their version dynamically via Hatch.

| File                                            | Update?                          | Description                                                  |
| ----------------------------------------------- | -------------------------------- | ------------------------------------------------------------ |
| `packages/core/src/silvasonic/core/__init__.py` | **YES — Single Source of Truth** | `__version__ = "X.Y.Z"`                                      |
| `pyproject.toml` (Root)                         | **YES**                          | `version = "X.Y.Z"`                                          |
| `ROADMAP.md` Status-Block                       | **YES**                          | `> **Status:** vX.Y.Z — Milestone`                           |
| `README.md` Status-Block                        | **YES**                          | `> **Status:** vX.Y.Z — Milestone`                           |
| `ROADMAP.md` Milestone table                    | **YES**                          | Set version status to `✅ Current`, mark previous as `✅ Done`, the next milestone as `🔨 In Progress`; more than one may be in progress |
| The milestone document                          | **YES**                          | Status, the tasks ticked with their evidence, the tasks moved to a later milestone by name, and the release notes: what a station can do with this release and what it cannot |
| `tests/system/test_database_migration_image.py` | **YES**                          | One line in `RELEASED_SCHEMA_VERSIONS`: the tag and the schema version it leaves on its stations (`SCHEMA_VERSION`). The migration step's system test then runs the next rollout over that state |
| Sub-package `pyproject.toml`                    | **NO**                           | Version is derived dynamically from `silvasonic-core`        |
| `uv.lock`                                       | **YES — Indirectly**             | Run `uv lock` to sync the lockfile after `pyproject.toml` bump  |

> [!IMPORTANT]
> The gate's stage **Release Consistency** (`check_release_consistency` in `scripts/check.py`) checks these rows: one version in `__init__.py`, `pyproject.toml` and `uv.lock`, the status lines of `ROADMAP.md` and `README.md`, exactly one `✅ Current` row with every row before it `✅ Done`, and each milestone document's status opening with its row's emoji. From the release commit on, the current milestone's document says `✅`: the candidate and the final tag share that commit.

> After bumping the versions in `pyproject.toml` and `__init__.py`, you **MUST** run `uv lock` to update the lockfile. Otherwise, the `uv lock --check` step will fail.

---

## 2. Run All Checks

All checks **must pass** before tagging:

```bash
just ci
```

This includes:

- **Ruff** — Linting & Formatting
- **ty** — Type Checking
- **pytest** — Unit, Integration, System & Smoke Tests
- **pip-audit** — Dependency Security Audit
- **uv lock --check** — Lock File Consistency
- **Containerfile Lint** — Hadolint, ansible-lint (deploy playbook) + Compose YAML Validation

The web package has its own gate, `pnpm run gate` in `web/`, and its end-to-end tests (`pnpm run test:e2e:container`); both pass as well.

> [!TIP]
> If you have a USB microphone connected, also run `just test-hw-all` to validate
> hardware detection, profile matching, and Recorder spawning with real devices.
> This is strongly recommended but not enforced by `just ci`.

If any check fails: **Fix → Commit → Re-run `just ci`**.

---

## 3. Commit, Push & Candidate Tag

> **🚨 AI DIRECTIVE:** AI Agents **MUST NEVER** execute the `git commit`, `git tag` or `git push` of a release on their own. Without a delegation an agent formats these commands as a copy-pasteable block for the human to execute. An agent runs them itself only when Kyell has delegated the release to its session in chat. A delegation covers no force push and no moving or deleting of a tag.

### Release Commit

The release commit holds the files of §1 and nothing else. In a checkout that other sessions share, stage them by path, never with `git add -A`:

```bash
git status
git add -- packages/core/src/silvasonic/core/__init__.py pyproject.toml uv.lock ROADMAP.md README.md docs/development/milestones/ tests/system/test_database_migration_image.py
git diff --cached --stat
git commit -m "release: vX.Y.Z — Milestone-Name"
```

### Push

The release commit is pushed to `dev`. `main` is never pushed by hand: the workflow "Auto-Merge to Main" (`.github/workflows/auto_merge.yml`) fast-forwards it to the commit whose "Silvasonic CI" run passed.

```bash
git push origin dev
```

Wait until the CI run of the release commit is green and `origin/main` points to it.

### Candidate Tag

```bash
git tag -a vX.Y.Z-rc.1 -m "vX.Y.Z-rc.1 — Milestone-Name, release candidate" <release commit>
git push origin vX.Y.Z-rc.1
```

> **Important:** Always use **annotated tags** (`-a`), never lightweight tags. Annotated tags include author, date, and message.

---

## 4. Station Run & Final Tag

The candidate is rolled out to a station with real microphones, by its tag, and runs there for at least two hours beside running Recorders. It passes when:

- the migration step ends at the schema version the release expects, with its backup written where it migrated (a station already at that version has nothing to migrate and gets no backup);
- every service reports healthy, on the images of the candidate;
- no Recorder restarted, and no audio is lost outside the stop gap of the rollout itself;
- the analysis backlog falls, and no service logs a locked database.

A candidate that fails is fixed on `dev` with a new commit, and the next candidate is `vX.Y.Z-rc.2`. A candidate that passes gets the final tag, on the same commit; its message names the CI run and the figures of the station run:

```bash
git tag -a vX.Y.Z -m "vX.Y.Z — Milestone-Name" <release commit>
git push origin vX.Y.Z
```

A pushed tag is never moved or deleted.

---

## 5. Post-Release

- [ ] The milestone document records the station run, if the final tag's message does not say enough
- [ ] Branches merged into `dev` and their worktrees are removed
- [ ] Optionally create a GitHub Release (recommended from v1.0.0 onwards with CHANGELOG)
