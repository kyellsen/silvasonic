#!/usr/bin/env bash
# Transfer one image to the station and load it there without the load
# competing with the Recorder for the station's disk.
#
# Loading every image through one `podman load` from a pipe wrote about 9 GB
# to the SD card of the measurement device in three and a half minutes (the
# whole archive to /var/tmp first, then the unpacked layers), and the two
# Recorders lost 16 s and 45 s of audio meanwhile (2026-12-05). So:
#
#   * one image at a time. `podman load` keeps its input in TMPDIR while it
#     unpacks, twice over when it reads a pipe (measured: 1.3 GB for an
#     archive of 648 MB) and once beside the file when it reads a file; those
#     copies go to RAM (SILVASONIC_LOAD_DIR, a tmpfs), so that only the
#     unpacked layers reach the disk;
#   * the load runs at the lowest CPU priority and at idle I/O priority,
#     which does little for the layers themselves: they are buffered writes
#     the kernel writes back on its own account. It is also the first process
#     the kernel kills when memory runs out (oom_score_adj 1000): a Recorder
#     started through the user's Podman socket runs at 200, an SSH command at
#     0, so without that the Recorder would go first (ADR-0020);
#   * after each image the script waits until the kernel has written the
#     dirty pages back, so the next image never adds to a backlog.
#
# The unpacking itself is not throttled: nothing a station user may set
# limits the write rate of one process (the io controller of cgroups is not
# delegated to users). What a rollout cost is therefore counted afterwards,
# by `measure_station.py --audio-loss-since`.
#
# Usage: transfer_image.sh IMAGE
#
# Environment:
#   SILVASONIC_SAVE_PODMAN       podman command that holds the image
#                                (default: podman)
#   SILVASONIC_WORK_DIR          directory on this machine for the archive
#   SILVASONIC_REMOTE            SSH target of the station; empty loads on
#                                this machine, which is how the dry run works
#   SILVASONIC_LOAD_PODMAN       podman command on the station (default: podman)
#   SILVASONIC_LOAD_DIR          tmpfs directory on the station for the copies
#                                podman keeps; its last component must be
#                                silvasonic-load, because it is emptied before
#                                and removed after each load
#                                (default: /dev/shm/silvasonic-load)
#   SILVASONIC_SETTLED_KB        Dirty + Writeback in /proc/meminfo at or
#                                below which the disk counts as settled
#                                (default: 65536)
#   SILVASONIC_SETTLE_TIMEOUT_S  longest wait for that; past it the script
#                                says so on stderr and goes on (default: 300)
#   SILVASONIC_FORCE_TRANSFER    set to 1 to skip the content-digest check and
#                                always save, stream and load the archive
#
# Exit codes: 0 loaded (or skipped because the station already holds the same
# image digest), 2 usage, 3 the station cannot hold the archive in RAM,
# anything else from podman or ssh.
set -euo pipefail

if [ "$#" -ne 1 ] || [ -z "${SILVASONIC_WORK_DIR:-}" ]; then
    echo "usage: SILVASONIC_WORK_DIR=<dir> $0 IMAGE" >&2
    exit 2
fi
image=$1
save_podman=${SILVASONIC_SAVE_PODMAN:-podman}
load_podman=${SILVASONIC_LOAD_PODMAN:-podman}
remote=${SILVASONIC_REMOTE:-}
load_dir=${SILVASONIC_LOAD_DIR:-/dev/shm/silvasonic-load}
settled_kb=${SILVASONIC_SETTLED_KB:-65536}
settle_timeout=${SILVASONIC_SETTLE_TIMEOUT_S:-300}
# The directory is emptied before and removed after the load, so it must be
# one of its own: /dev/shm itself holds Podman's lock file.
case "$load_dir" in
    /*/silvasonic-load) ;;
    *)
        echo "SILVASONIC_LOAD_DIR must be an absolute path that ends in /silvasonic-load: $load_dir" >&2
        exit 2
        ;;
esac
# Memory the station keeps free beside the copies held in RAM.
reserve_kb=524288

on_station() {
    if [ -n "$remote" ]; then
        ssh -o BatchMode=yes "$remote" "$1"
    else
        bash -c "$1"
    fi
}

# Content-based digest check: Podman's 64-hex image ID is invariant across
# docker-archive save/load. If the station already holds this exact image ID
# under an earlier tag or commit, retag it there and skip saving, streaming,
# loading and waiting for dirty pages.
if [ "${SILVASONIC_FORCE_TRANSFER:-0}" != "1" ]; then
    # Word splitting is wanted: the podman command carries its own arguments.
    # shellcheck disable=SC2086
    image_id=$($save_podman image inspect --format '{{.Id}}' "$image" 2>/dev/null || true)
    image_id=${image_id#sha256:}
    case "$image_id" in
        [0-9a-f][0-9a-f][0-9a-f][0-9a-f]*)
            if on_station "$load_podman image exists '$image_id'" 2>/dev/null; then
                on_station "$load_podman tag '$image_id' '$image'"
                echo "$image: unchanged digest (${image_id:0:12}), skipped transfer"
                exit 0
            fi
            ;;
    esac
fi

name=$(printf '%s' "$image" | tr -c 'A-Za-z0-9._-' '_')
archive=$SILVASONIC_WORK_DIR/$name.tar
mkdir -p "$SILVASONIC_WORK_DIR"
trap 'rm -f "$archive"' EXIT

# Word splitting is wanted: the podman command carries its own arguments.
# shellcheck disable=SC2086
$save_podman save --format docker-archive -o "$archive" "$image"
size_kb=$(( ($(stat -c %s "$archive") + 1023) / 1024 ))

# Two copies of the archive in RAM must leave the stack its memory.
# What an interrupted load left behind would count against this one.
on_station "
set -eu
rm -rf '$load_dir'
mkdir -p '$load_dir'
if [ \"\$(stat -f -c %T '$load_dir')\" != tmpfs ]; then
    echo \"$load_dir is not on a tmpfs; the copy podman keeps would go to disk\" >&2
    exit 3
fi
available=\$(awk '/^MemAvailable:/ {print \$2}' /proc/meminfo)
free=\$(df -k --output=avail '$load_dir' | tail -1)
if [ -z \"\$available\" ] || [ -z \"\$free\" ]; then
    echo \"$image: cannot read the station's available memory or the space in $load_dir\" >&2
    exit 3
fi
if [ \$(( 2 * $size_kb + $reserve_kb )) -gt \"\$available\" ] || [ \$(( 2 * $size_kb )) -gt \"\$free\" ]; then
    echo \"$image: loading takes twice the archive's $size_kb kB in RAM; the station has \$available kB of memory available and \$free kB free in $load_dir\" >&2
    exit 3
fi
"

on_station "
set -eu
trap 'rm -rf \"$load_dir\"' EXIT
TMPDIR='$load_dir' choom -n 1000 -- nice -n 19 ionice -c 3 $load_podman load --quiet
rm -rf '$load_dir'
waited=0
while :; do
    dirty=\$(awk '/^(Dirty|Writeback):/ {sum += \$2} END {print sum}' /proc/meminfo)
    if [ \"\$dirty\" -le $settled_kb ]; then
        break
    fi
    if [ \"\$waited\" -ge $settle_timeout ]; then
        echo \"$image: \$dirty kB still dirty after $settle_timeout s, going on\" >&2
        break
    fi
    sleep 2
    waited=\$(( waited + 2 ))
done
echo \"$image: loaded, disk settled after \$waited s\"
" < "$archive"
