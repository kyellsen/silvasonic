# ==============================================================================
# Silvasonic justfile
# ==============================================================================

set shell := ["bash", "-euo", "pipefail", "-c"]

# System Python for bootstrapping (before .venv exists)
BOOTSTRAP_PYTHON := "python3"

# .env is loaded by the Python scripts (scripts/compose.py)

# ==============================================================================
# TARGETS
# ==============================================================================

# 🛟  Zeigt diese Hilfe an
[private]
default:
    @just --list

# 🛠️  Initialisiert das Projekt (uv sync, hooks, workspace)
alias s := setup
setup:
    @{{ BOOTSTRAP_PYTHON }} scripts/setup.py

# Wire the versioned git hooks into this clone (setup does it too)
install-hooks:
    #!/usr/bin/env bash
    set -euo pipefail
    want=scripts/git-hooks
    have=$(git config --get core.hooksPath || true)
    if [ "$have" = "$want" ]; then echo "✅ core.hooksPath → $want (already)"; exit 0; fi
    if [ -n "$have" ] && [ "$(git rev-parse --git-dir)" != "$(git rev-parse --git-common-dir)" ]; then
      echo "❌ core.hooksPath is '$have' in the config this worktree shares with the main checkout -- change it there, not from a worktree"
      exit 1
    fi
    git config core.hooksPath "$want"
    echo "✅ core.hooksPath → $want"

# Remove the git hooks from this clone
uninstall-hooks:
    git config --unset core.hooksPath || true
    @echo "✅ core.hooksPath unset"

# ==============================================================================
# CONTAINER LIFECYCLE (Podman)
# ==============================================================================

# 🔨 Baut die Container-Images
alias b := build
build *services:
    @{{ BOOTSTRAP_PYTHON }} scripts/build.py {{services}}

# 🚀 Startet die Silvasonic Services
start:
    @{{ BOOTSTRAP_PYTHON }} scripts/start.py

# 🛑 Stoppt alle Silvasonic Services
stop:
    @{{ BOOTSTRAP_PYTHON }} scripts/stop.py

# 🔄 Stoppt und startet die Services neu (Recorder laufen weiter, ADR-0013)
restart:
    @{{ BOOTSTRAP_PYTHON }} scripts/stop.py --keep-tier2
    @{{ BOOTSTRAP_PYTHON }} scripts/start.py

# 🗄️ Migriert die Datenbank mit den Images dieses Stands; der Stack läuft weiter (ADR-0039)
migrate:
    @{{ BOOTSTRAP_PYTHON }} scripts/migrate.py

# ⬆️ Update nach neuen Images: erst migrieren, nur bei Exit 0 neu starten (Recorder laufen weiter)
update: migrate restart

# 🔄 Startet einen bestimmten Service neu (z.B. just rs api)
rs service:
    @{{ BOOTSTRAP_PYTHON }} -c 'import sys; sys.path.insert(0, "./scripts"); from compose import compose; compose("restart", "{{service}}")'

# 📜 Zeigt die aggregierten Logs aller Services an
logs:
    @{{ BOOTSTRAP_PYTHON }} scripts/logs.py

# 📊 Zeigt den Status aller Services an
status:
    @{{ BOOTSTRAP_PYTHON }} scripts/status.py

# 🧨 Factory Reset (stack-reset, setup, build, start)
reset: stack-reset setup build start

# ==============================================================================
# CODE QUALITY
# ==============================================================================

# 🔧 Run the auto-fixers (ruff format, lint fixes)
fix *args:
    @{{ BOOTSTRAP_PYTHON }} scripts/fix.py {{args}}

# 🔍 Nur Ruff Lint (Read-Only, kein Auto-Fix)
lint:
    @{{ BOOTSTRAP_PYTHON }} scripts/lint.py

# 📈 Prints the repository Lines of Code statistics
loc:
    @uv run scripts/loc.py

# 🔍 Fast quality gate (static checks + selective boundary gates; pass --full for Dep Audit + Containerfile Lint)
alias c := check
check *targets:
    @{{ BOOTSTRAP_PYTHON }} scripts/check.py {{targets}}

# 🦀 Rust static checks (cargo fmt --check + cargo clippy -- -D warnings)
check-rust:
    @{{ BOOTSTRAP_PYTHON }} scripts/rust_gate.py static

# 🕵️ Verify (Code Quality + Unit, Rust & Integration Tests) -> ~35s
alias v := verify
verify *targets:
    @{{ BOOTSTRAP_PYTHON }} scripts/check.py --verify {{targets}}

# 🧬 CI Pipeline (obeys TIERS_BASE; pass --full to run every stage)
ci *args:
    @{{ BOOTSTRAP_PYTHON }} scripts/ci.py {{args}}

# ⚡ Fast CI slice: static gate + push tiers ([tool.tiers].push; obeys TIERS_BASE)
ci-push *args:
    @{{ BOOTSTRAP_PYTHON }} scripts/ci.py --mode push {{args}}

# 🏭 Remaining CI slice: every tier after ci-push (obeys TIERS_BASE)
ci-rest *args:
    @{{ BOOTSTRAP_PYTHON }} scripts/ci.py --mode rest {{args}}

# 🚀 Run selected CI tiers on a clean tree, push, and mark HEAD with local-ci
[positional-arguments]
push *args:
    @{{ BOOTSTRAP_PYTHON }} scripts/attest.py --push "$@"

# 🔏 Run full CI locally on a clean tree and attest HEAD via GitHub commit status (local-ci)
[positional-arguments]
attest *args:
    @{{ BOOTSTRAP_PYTHON }} scripts/attest.py "$@"

# 🔀 Push feature branch, open (or reuse) PR against main, and enable auto-merge
[positional-arguments]
pr *args:
    @{{ BOOTSTRAP_PYTHON }} scripts/pr.py "$@"

# ⚡ Fast single-service arm64 deploy to the desk test Pi (0 s recording gap)
[positional-arguments]
deploy-dev *args:
    @{{ BOOTSTRAP_PYTHON }} scripts/deploy_dev.py "$@"

# 📦 Build a local native release tarball for the host architecture into .tmp/releases/
[positional-arguments]
release-local *args:
    @{{ BOOTSTRAP_PYTHON }} scripts/build_release.py --output-dir .tmp/releases "$@"

# 💿 Build a local A/B slot image (boot.img, root.img, manifest) for the Station VM (amd64)
[positional-arguments]
image-vm *args:
    @{{ BOOTSTRAP_PYTHON }} scripts/build_image.py --arch amd64 --output-dir .tmp/images/vm "$@"

# ==============================================================================
# TESTING
# ==============================================================================

# 🧪 Run the fast unit tests (mocked, no external services; pass --cov for coverage)
test-unit *args:
    @{{ BOOTSTRAP_PYTHON }} scripts/test.py unit {{args}}

# 🦀 Run the Rust recorder unit and integration tests (cargo test)
test-rust:
    @{{ BOOTSTRAP_PYTHON }} scripts/test.py rust

# 🐢 Run the integration tests (testcontainers starts the DB automatically; pass --cov for coverage)
test-int *args:
    @{{ BOOTSTRAP_PYTHON }} scripts/test.py integration {{args}}

# 💨 Smoke tests (native station services + built fleet server image)
test-smoke:
    @{{ BOOTSTRAP_PYTHON }} scripts/test.py smoke

# 🔧 System lifecycle tests (Podman + built images, no hardware needed)
test-system:
    @{{ BOOTSTRAP_PYTHON }} scripts/test.py system

# 🎤 Hardware system tests (automated, no input prompts)
test-hw:
    @{{ BOOTSTRAP_PYTHON }} scripts/test.py system_hw_auto

# 🔌 Interactive hardware system tests (manual unplugging at the console)
test-hw-manual:
    @{{ BOOTSTRAP_PYTHON }} scripts/test.py system_hw_manual

# 🤖 All hardware tests (automated and manual combined)
test-hw-all:
    @{{ BOOTSTRAP_PYTHON }} scripts/test.py system_hw_all

# 🧪 Quick dev tests (unit + integration, no system/smoke/e2e; pass --cov for coverage)
test *args:
    @{{ BOOTSTRAP_PYTHON }} scripts/test.py test {{args}}

# 🏭 All tests except hardware (unit + int + system + smoke + e2e)
test-all:
    @{{ BOOTSTRAP_PYTHON }} scripts/test.py all

# 📈 Kombinierte Test-Coverage (Unit + Int + System + Smoke + E2E)
test-cov-all:
    @{{ BOOTSTRAP_PYTHON }} scripts/test.py cov-all

# 🕸️  Run the end-to-end Playwright tests
test-e2e:
    @{{ BOOTSTRAP_PYTHON }} scripts/test.py e2e

# 📦 Run the station-in-a-box system tests (Debian 13 + systemd under rootless Podman)
test-box:
    @{{ BOOTSTRAP_PYTHON }} scripts/test.py box

# 🖥️ Build the Debian 13 station VM base/slot images and Stage 2 bundle once per content
build-vm *args:
    @uv run python -m silvasonic.test_utils.station_vm build {{args}}

# 🖥️ Run the station VM tests offline against images built by `just build-vm`
test-vm:
    @{{ BOOTSTRAP_PYTHON }} scripts/test.py vm

# 💿 Prepare cached A/B slot images, ephemeral test certs, signed bundles, and 6-partition GPT disk
build-vm-slots *args:
    @uv run python -m silvasonic.test_utils.station_vm build-slots {{args}}

# 🔁 Run the real-image A/B slot rehearsal offline in parallel (2 GiB/guest, up to 4 guests)
test-vm-slots:
    @{{ BOOTSTRAP_PYTHON }} scripts/test.py vm-slots

# 💥 Run the A/B slot fault rehearsal (cases 4, 5, 6, 10, 11; 30-min target, up to 4 guests)
test-vm-slots-faults:
    @{{ BOOTSTRAP_PYTHON }} scripts/test.py vm-slots-faults

# ==============================================================================
# MAINTENANCE & DOCS
# ==============================================================================

# 🧹 Räumt Root-Verzeichnis auf (.trash/ Quarantäne) und löscht Caches
clear:
    @{{ BOOTSTRAP_PYTHON }} scripts/clear.py

# 🧼 Destructive stack reset: clear + delete container volumes and workspace
stack-reset:
    @{{ BOOTSTRAP_PYTHON }} scripts/clean.py

# ⚠️  Deprecated alias for `just stack-reset`
clean:
    @echo "⚠️  'just clean' is deprecated for destructive resets — use 'just stack-reset' instead." >&2
    @just stack-reset

# ☢️  stack-reset + .venv + alle Silvasonic Container/Volumes/Networks/Images löschen
nuke:
    @{{ BOOTSTRAP_PYTHON }} scripts/nuke.py

# 🗑️  Entfernt dangling Container-Images
prune:
    @{{ BOOTSTRAP_PYTHON }} scripts/prune.py

# 📚 Startet den lokalen MkDocs Server inkl. Live-Reload
docs:
    @echo "Starting docs server on http://localhost:8085..."
    @uv run mkdocs serve -a 0.0.0.0:8085 --open

# 📦 Baut die statische Dokumentation (Output: site/)
docs-build:
    @uv run mkdocs build
