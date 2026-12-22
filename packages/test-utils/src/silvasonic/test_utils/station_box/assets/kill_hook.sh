#!/bin/sh
# Box-only PATH hook for deterministic hard-kill tests (R4(e)).
# Installed strictly into ephemeral /run/box-hooks during one interrupted
# install.py run (vanishes automatically on container SIGKILL + restart).
#
# Configuration is read from "${BOX_HOOK_CONFIG:-$0.conf}" when present (needed
# because deploy/native/install.py scrubs the environment to _minimal_user_env()
# when invoking runuser), with environment variables as fallback.
#
# Required settings:
#   BOX_HOOK_REAL          path to real binary to exec when not triggering
#   BOX_HOOK_READY_FILE    path created atomically when the kill point is hit
# Optional trigger conditions (at least one must be set; all set ones must match):
#   BOX_HOOK_TRIGGER_FILE     triggers when this path exists
#   BOX_HOOK_SYMLINK_PATH     triggers when this symlink points to BOX_HOOK_SYMLINK_TARGET
#   BOX_HOOK_SYMLINK_TARGET   expected readlink value for BOX_HOOK_SYMLINK_PATH
#   BOX_HOOK_MATCH_ARG        triggers when any positional arg equals this string
#   BOX_HOOK_REFILL           space-separated files created, if absent, before the real binary
#                             runs, owned like their directory (feeds a later cleanup)
#   BOX_HOOK_HOLD_S           seconds to sleep while waiting for SIGKILL (default: 300)
set -eu

CONF_FILE="${BOX_HOOK_CONFIG:-${0}.conf}"
if [ -f "$CONF_FILE" ]; then
    # shellcheck disable=SC1090
    . "$CONF_FILE"
fi

REAL_BIN="${BOX_HOOK_REAL:?BOX_HOOK_REAL is required}"
READY_FILE="${BOX_HOOK_READY_FILE:?BOX_HOOK_READY_FILE is required}"
HOLD_S="${BOX_HOOK_HOLD_S:-300}"

should_trigger=1
any_condition=0

if [ -n "${BOX_HOOK_TRIGGER_FILE:-}" ]; then
    any_condition=1
    if [ ! -e "$BOX_HOOK_TRIGGER_FILE" ]; then
        should_trigger=0
    fi
fi

if [ -n "${BOX_HOOK_SYMLINK_PATH:-}" ]; then
    any_condition=1
    current_target="$(readlink "$BOX_HOOK_SYMLINK_PATH" 2>/dev/null || true)"
    if [ "$current_target" != "${BOX_HOOK_SYMLINK_TARGET:-}" ]; then
        should_trigger=0
    fi
fi

if [ -n "${BOX_HOOK_MATCH_ARG:-}" ]; then
    any_condition=1
    arg_matched=0
    for arg in "$@"; do
        if [ "$arg" = "$BOX_HOOK_MATCH_ARG" ]; then
            arg_matched=1
            break
        fi
    done
    if [ "$arg_matched" -ne 1 ]; then
        should_trigger=0
    fi
fi

if [ "$any_condition" -eq 1 ] && [ "$should_trigger" -eq 1 ]; then
    tmp_ready="${READY_FILE}.tmp.$$"
    printf 'ready\n' > "$tmp_ready"
    mv -f "$tmp_ready" "$READY_FILE"
    if [ "$HOLD_S" -gt 0 ] 2>/dev/null; then
        sleep "$HOLD_S"
    fi
fi

for refill in ${BOX_HOOK_REFILL:-}; do
    if [ ! -e "$refill" ]; then
        printf 'placeholder\n' > "$refill"
        chown --reference="$(dirname "$refill")" "$refill"
    fi
done

exec "$REAL_BIN" "$@"
