#!/bin/sh
# Box test shim for udevadm: systemd-udevd does not run inside a rootless
# container without writable /sys. Only `udevadm control --reload` (called by
# deploy/native/install.py after writing /etc/udev/rules.d/90-silvasonic-recorder.rules)
# is accepted as a no-op; any other invocation fails loudly.
set -eu

if [ "$#" -eq 2 ] && [ "$1" = "control" ] && [ "$2" = "--reload" ]; then
    exit 0
fi

printf 'box udevadm shim: unexpected invocation: %s\n' "$*" >&2
exit 1
