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
available=" $(cat "$CG/cgroup.controllers") "
case "$available" in
    *" memory "*) ;;
    *)
        echo "box_init: no memory controller in $CG (found:$available);" \
            "rootless Podman needs a systemd user session that delegates it" >&2
        exit 1
        ;;
esac
wanted=""
for controller in cpu io memory pids; do
    case "$available" in *" $controller "*) wanted="$wanted +$controller" ;; esac
done
mkdir -p "$CG/init.scope"
echo $$ > "$CG/init.scope/cgroup.procs"
# An exec can still win that race, and the harness's first one waits for systemd while this
# loop waits for it to leave: move whoever sits in the root cgroup instead of waiting.
empty_root_cgroup() {
    for pid in $(cat "$CG/cgroup.procs" 2>/dev/null); do
        echo "$pid" 2>/dev/null > "$CG/init.scope/cgroup.procs" || :
    done
}
tries=0
until echo "$wanted" 2>/dev/null > "$CG/cgroup.subtree_control"; do
    tries=$((tries + 1))
    if [ "$tries" -ge 100 ]; then
        echo "box_init: cannot enable$wanted in $CG" >&2
        exit 1
    fi
    empty_root_cgroup
    sleep 0.1
done

exec "${BOX_INIT:-/lib/systemd/systemd}"
