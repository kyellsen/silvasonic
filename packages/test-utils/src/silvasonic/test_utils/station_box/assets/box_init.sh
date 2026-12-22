#!/bin/sh
# Box-only PID 1 prologue: give systemd what a real host gives it, then become systemd.
set -eu

# In a container systemd leaves mount propagation private, and then no service sees its
# LoadCredential= directory; on a host it is shared from the start.
mount --make-rshared /

# A `podman exec` that arrives before systemd enables the cgroup controllers sits in the
# root cgroup and blocks that for the whole life of the box (no process may live beside
# child groups): no service would have a memory reading. Enable them before anyone asks.
CG="${BOX_CGROUP_ROOT:-/sys/fs/cgroup}"
mkdir -p "$CG/init.scope"
echo $$ > "$CG/init.scope/cgroup.procs"
tries=0
until echo "+cpu +io +memory +pids" 2>/dev/null > "$CG/cgroup.subtree_control"; do
    tries=$((tries + 1))
    if [ "$tries" -ge 100 ]; then
        echo "box_init: cannot enable the cgroup controllers in $CG" >&2
        exit 1
    fi
    sleep 0.1
done

exec "${BOX_INIT:-/lib/systemd/systemd}"
