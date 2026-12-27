#!/usr/bin/env bash
# The gate that `workpack` runs in a package's clone before it spends a review
# (`gate` in workpack.toml). It judges the commit with the project's own tools,
# taken from the checkout the clone was made from. Its logs go to the clone's
# git-ignored .tmp/gate/, pytest's temporary files to a folder outside the clone:
# tests that walk up from tmp_path must not find the repository above them.
#
#   1. Ruff, check and format, on the Python files the package changed
#   2. the type-ignore rule of scripts/check.py
#   3. ty check on the clone's own sources (with [tool.ty] from pyproject.toml)
#   4. the repo-wide unit suite on the clone's sources, run via the project's
#      pytest script with arguments derived from scripts/test.py (cmd_unit)
#   5. the integration suite (cmd_integration from scripts/test.py), when the
#      package changed Python under packages/, services/, or central/, a file under
#      tests/integration/, a migration, or a file under fixtures/ (needs the
#      user's Podman socket; skipped with one line without one)
#   6. cargo fmt, clippy and test, when the package changed Rust; the Rust test
#      of the native units alone, when it changed deploy/native/ only
#   7. the web gate and the recorded browser specs (via the pytest script), when
#      the package changed web/ (the browser run needs the user's Podman socket
#      and is skipped without one)
#
# When the package changed a migration or a database fixture, the gate also
# prints one `gate: not run here:` block (green or red) noting that the system
# tier loads database fixtures inside built images and listing the matching
# tests under tests/system/ and tests/smoke/ found by search at gate time.
#
# It is not `just check`: a just recipe in a clone sets the clone up (virtualenv,
# git hooks), and the builder's next commit would run those hooks in its sandbox.
# SILVASONIC_HEAVY may name a wrapper that keeps heavy runs of parallel sessions
# in turn; the unit suite, integration suite, cargo, the web gate and the
# recorded browser run then run through it.
set -u

project=$(git remote get-url origin) || exit 2
venv=$project/.venv/bin
if [ ! -x "$venv/python" ] || [ ! -x "$venv/pytest" ]; then
  echo "gate: no virtualenv at $project/.venv; run 'just setup' in the project"
  exit 2
fi
if command -v uv > /dev/null 2>&1; then
  uv_out=""
  uv_rc=0
  uv_out=$(cd "$project" && uv sync --check --offline --frozen --all-packages --all-extras 2>&1) || uv_rc=$?
  if [ "$uv_rc" -ne 0 ]; then
    if [ "$uv_rc" -eq 1 ] && printf '%s\n' "$uv_out" | grep -qiE 'outdated|out of sync|would (install|uninstall|upgrade|downgrade|create|reinstall)'; then
      echo "gate: virtualenv at $project/.venv is out of step with $project/uv.lock; run 'uv sync --frozen --all-packages --all-extras' in $project"
    else
      uv_last=$(
        printf '%s\n' "$uv_out" | awk '
          NF {
            if (/^[[:space:]]+/) { line = line " " $0 }
            else { line = $0 }
          }
          END { print line }
        ' | tr -s '[:space:]' ' '
      )
      echo "gate: uv sync --check failed in $project (exit $uv_rc): ${uv_last:-no output}"
    fi
    exit 2
  fi
else
  echo "gate: uv not on PATH; skipping virtualenv check against $project/uv.lock"
fi
base=$(git merge-base HEAD "${WORKPACK_GATE_BASE:-origin/main}") || exit 2
mapfile -t changed_all < <(git diff --name-only "$base" HEAD)
mapfile -t changed < <(git diff --name-only --diff-filter=ACMR "$base" HEAD)
out=$PWD/.tmp/gate
scratch=${WORKPACK_GATE_TMP:-/var/tmp}/$(basename "$project")-workpack-gate/$(basename "$PWD")
mkdir -p "$out" "$scratch"
heavy=()
[ -n "${SILVASONIC_HEAVY:-}" ] && [ -x "$SILVASONIC_HEAVY" ] && heavy=("$SILVASONIC_HEAVY")
socket=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/podman/podman.sock
failed=()

step() { # step [--head] <name> <log> <command ...>: run, keep the log, print 40 lines when red
  local slice="tail"
  if [ "$1" = "--head" ]; then
    slice="head"
    shift
  fi
  local name=$1 log=$out/$2
  shift 2
  if "$@" > "$log" 2>&1; then
    echo "gate: $name: ok ($(tail -n 1 "$log" | tr -d '=' | cut -c1-90))"
  else
    echo "gate: $name: FAILED"
    "$slice" -n 40 "$log" | cut -c1-300
    failed+=("$name")
  fi
}

touched() {
  [ "${#changed_all[@]}" -gt 0 ] && printf '%s\n' "${changed_all[@]}" | grep -q -E "$1"
}

tier_args() { # tier_args <scripts/test.py function>: print pytest args, one per line
  "$venv/python" -c '
import os, sys
sys.path.insert(0, os.path.abspath("scripts"))
import test
cmd = getattr(test, sys.argv[1])()
if cmd[:3] != ["uv", "run", "pytest"]:
    raise SystemExit(f"unexpected pytest prefix from scripts/test.py:{sys.argv[1]}: {cmd[:3]!r}")
for arg in cmd[3:]:
    print(arg)
' "$1"
}

mapfile -t python_files < <(
  if [ "${#changed[@]}" -gt 0 ]; then
    printf '%s\n' "${changed[@]}" | grep -E '\.py$' || true
  fi
)
if [ "${#python_files[@]}" -gt 0 ]; then
  step "ruff check" ruff_check.txt "$venv/ruff" check -- "${python_files[@]}"
  step "ruff format" ruff_format.txt "$venv/ruff" format --check -- "${python_files[@]}"
fi

step "type-ignore rule" type_ignore.txt "$venv/python" -c \
  'import sys; sys.path.insert(0, "scripts"); import check; check.check_type_ignores()'

source_dirs=()
for dir in "$PWD"/packages/*/src "$PWD"/services/*/src "$PWD"/central/*/src; do
  [ -d "$dir" ] && source_dirs+=("$dir")
done

ty_extra_paths=()
for dir in "${source_dirs[@]}"; do
  ty_extra_paths+=(--extra-search-path "$dir")
done

step --head "ty check" ty_check.txt "$venv/ty" check \
  --no-progress --color never --python "$project/.venv" "${ty_extra_paths[@]}"

sources=$(
  IFS=:
  echo "${source_dirs[*]}"
)

unit_args_raw=$(tier_args cmd_unit) || {
  echo "gate: failed to read cmd_unit from scripts/test.py" >&2
  exit 2
}
mapfile -t unit_args <<< "$unit_args_raw"
step "unit suite" unit.txt "${heavy[@]}" env \
  OPENBLAS_NUM_THREADS="${OPENBLAS_NUM_THREADS:-1}" \
  OMP_NUM_THREADS="${OMP_NUM_THREADS:-1}" \
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$sources" \
  "$venv/pytest" "${unit_args[@]}" \
  -rfEs -p no:cacheprovider --basetemp="$scratch/pytest"
grep -E '^(FAILED|ERROR) ' "$out/unit.txt" | cut -c1-240 | head -n 20

cargo_environment() {
  [ -d "$PWD/.tmp/cargo-home" ] && export CARGO_HOME=$PWD/.tmp/cargo-home
  if command -v brew > /dev/null; then
    PKG_CONFIG_PATH="$(brew --prefix)/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
    export PKG_CONFIG_PATH
  fi
}

integration_trigger='^(packages|services|central)/.*\.py$|(^|/)tests/integration/|^(packages|services|central)/.*/migrations/|^migrations/|^(packages|services|central|tests)/(.*/)?fixtures/|^fixtures/|^crates/silvasonic-network-helper/'
if touched "$integration_trigger"; then
  if [ -S "$socket" ]; then
    if [ -f Cargo.toml ] && command -v cargo > /dev/null 2>&1; then
      cargo_environment
      step "build network-helper" build_network_helper.txt "${heavy[@]}" \
        cargo build --bin silvasonic-network-helper --offline --locked
    fi
    integration_args_raw=$(tier_args cmd_integration) || {
      echo "gate: failed to read cmd_integration from scripts/test.py" >&2
      exit 2
    }
    mapfile -t integration_args <<< "$integration_args_raw"
    step "integration suite" integration.txt "${heavy[@]}" env \
      DOCKER_HOST="unix://$socket" TESTCONTAINERS_RYUK_DISABLED=true \
      OPENBLAS_NUM_THREADS="${OPENBLAS_NUM_THREADS:-1}" \
      OMP_NUM_THREADS="${OMP_NUM_THREADS:-1}" \
      PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$sources" \
      "$venv/pytest" "${integration_args[@]}" \
      -rfEs -p no:cacheprovider --basetemp="$scratch/pytest-integration"
    grep -E '^(FAILED|ERROR) ' "$out/integration.txt" | cut -c1-240 | head -n 20
  else
    echo "gate: integration suite: skipped, no Podman socket at $socket"
  fi
fi

if [ -f Cargo.toml ] && touched '^(crates/|Cargo\.(toml|lock)$)'; then
  cargo_environment
  step "cargo fmt" cargo_fmt.txt cargo fmt --all -- --check
  step "cargo clippy" cargo_clippy.txt "${heavy[@]}" \
    cargo clippy --workspace --all-targets --offline --locked -- -D warnings
  step "cargo test" cargo_test.txt "${heavy[@]}" \
    cargo test --workspace --offline --locked -j 4
elif [ -f Cargo.toml ] && touched '^deploy/native/'; then
  # One Rust test pins the native units, the udev rule and their README.
  cargo_environment
  step "cargo test (native units)" cargo_test.txt "${heavy[@]}" \
    cargo test --offline --locked -j 4 -p silvasonic-recorder --test native_units
fi

if touched '^web/'; then
  step "web dependencies" pnpm_install.txt pnpm --dir web install --frozen-lockfile --offline
  step "web gate" web_gate.txt "${heavy[@]}" pnpm --dir web run gate
  if [ -S "$socket" ]; then
    step "recorded browser run" browser.txt "${heavy[@]}" env \
      DOCKER_HOST="unix://$socket" TESTCONTAINERS_RYUK_DISABLED=true \
      PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$sources" \
      "$venv/pytest" tests/e2e/test_app_recorded.py -m e2e \
      -p no:cov --override-ini 'addopts="--import-mode=importlib"' \
      -p no:cacheprovider -q --basetemp="$scratch/pytest-e2e"
  else
    echo "gate: recorded browser run: skipped, no Podman socket at $socket"
  fi
fi

migration_or_db_fixture='^(packages|services|central)/.*/migrations/|^migrations/|^(packages|services|central|tests)/(.*/)?fixtures/database/|^fixtures/database/'
if touched "$migration_or_db_fixture"; then
  not_run_dirs=()
  for dir in tests/system tests/smoke; do
    [ -d "$dir" ] && not_run_dirs+=("$dir")
  done
  not_run_tests=()
  if [ "${#not_run_dirs[@]}" -gt 0 ]; then
    mapfile -t not_run_tests < <(
      grep -rlE --include='test_*.py' \
        'fixtures/database|fixtures["'\''][[:space:]]*/[[:space:]]*["'\'']database|database\.migrate|database-migrate|migrate_database' \
        "${not_run_dirs[@]}" | LC_ALL=C sort || true
    )
  fi
  echo "gate: not run here: the system tier loads database fixtures inside built images and was not run here"
  if [ "${#not_run_tests[@]}" -gt 0 ]; then
    for test_file in "${not_run_tests[@]}"; do
      echo "gate: not run here:   $test_file"
    done
  fi
fi

if [ "${#failed[@]}" -gt 0 ]; then
  echo "gate: red: ${failed[*]}"
  exit 1
fi
echo "gate: green"
