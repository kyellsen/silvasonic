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
#   4. the repo-wide unit suite on the clone's sources
#   5. cargo fmt, clippy and test, when the package changed Rust
#   6. the web gate and the recorded browser specs, when the package changed
#      web/ (the browser run needs the user's Podman socket and is skipped
#      without one)
#
# It is not `just check`: a just recipe in a clone sets the clone up (virtualenv,
# git hooks), and the builder's next commit would run those hooks in its sandbox.
# SILVASONIC_HEAVY may name a wrapper that keeps heavy runs of parallel sessions
# in turn; the unit suite, cargo and the web gate then run through it.
set -u

project=$(git remote get-url origin) || exit 2
venv=$project/.venv/bin
[ -x "$venv/python" ] || {
  echo "gate: no virtualenv at $project/.venv; run 'just setup' in the project"
  exit 2
}
base=$(git merge-base HEAD "${WORKPACK_GATE_BASE:-origin/main}") || exit 2
mapfile -t changed < <(git diff --name-only --diff-filter=ACMR "$base" HEAD)
out=$PWD/.tmp/gate
scratch=${WORKPACK_GATE_TMP:-/var/tmp}/$(basename "$project")-workpack-gate/$(basename "$PWD")
mkdir -p "$out" "$scratch"
heavy=()
[ -n "${SILVASONIC_HEAVY:-}" ] && [ -x "$SILVASONIC_HEAVY" ] && heavy=("$SILVASONIC_HEAVY")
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
touched() { printf '%s\n' "${changed[@]}" | grep -q -E "$1"; }

mapfile -t python_files < <(printf '%s\n' "${changed[@]}" | grep -E '\.py$')
if [ "${#python_files[@]}" -gt 0 ]; then
  step "ruff check" ruff_check.txt "$venv/ruff" check -- "${python_files[@]}"
  step "ruff format" ruff_format.txt "$venv/ruff" format --check -- "${python_files[@]}"
fi

step "type-ignore rule" type_ignore.txt "$venv/python" -c \
  'import sys; sys.path.insert(0, "scripts"); import check; check.check_type_ignores()'

source_dirs=()
for dir in "$PWD"/packages/*/src "$PWD"/services/*/src; do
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
step "unit suite" unit.txt "${heavy[@]}" env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$sources" \
  "$venv/python" -m pytest -m unit -n 4 -p no:cacheprovider -q --basetemp="$scratch/pytest"
grep -E '^(FAILED|ERROR) ' "$out/unit.txt" | cut -c1-240 | head -n 20

if [ -f Cargo.toml ] && touched '^(crates/|Cargo\.(toml|lock)$)'; then
  [ -d "$PWD/.tmp/cargo-home" ] && export CARGO_HOME=$PWD/.tmp/cargo-home
  if command -v brew > /dev/null; then
    PKG_CONFIG_PATH="$(brew --prefix)/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
    export PKG_CONFIG_PATH
  fi
  step "cargo fmt" cargo_fmt.txt cargo fmt --all -- --check
  step "cargo clippy" cargo_clippy.txt "${heavy[@]}" \
    cargo clippy --workspace --all-targets --offline --locked -- -D warnings
  step "cargo test" cargo_test.txt "${heavy[@]}" \
    cargo test --workspace --offline --locked -j 4
fi

if touched '^web/'; then
  step "web dependencies" pnpm_install.txt pnpm --dir web install --frozen-lockfile --offline
  step "web gate" web_gate.txt "${heavy[@]}" pnpm --dir web run gate
  socket=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/podman/podman.sock
  if [ -S "$socket" ]; then
    step "recorded browser run" browser.txt "${heavy[@]}" env \
      DOCKER_HOST="unix://$socket" TESTCONTAINERS_RYUK_DISABLED=true \
      PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$sources" \
      "$venv/python" -m pytest tests/e2e/test_app_recorded.py -m e2e \
      -p no:cacheprovider -q --basetemp="$scratch/pytest-e2e"
  else
    echo "gate: recorded browser run: skipped, no Podman socket at $socket"
  fi
fi

if [ "${#failed[@]}" -gt 0 ]; then
  echo "gate: red: ${failed[*]}"
  exit 1
fi
echo "gate: green"
