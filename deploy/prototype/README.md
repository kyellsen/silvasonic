# Prototype Station

> **Status:** AS-IS — the flash script, the playbook and the measurement script exist and pass their checks. The flash script installed the [measurement device](https://github.com/kyellsen/silvasonic/blob/main/docs/hardware.md#measurement-device) on 2026-12-05; the playbook and the measurement script first ran on it the same day.

Installs one git ref of this repository on a Raspberry Pi and measures what it costs the device. It serves the hardware measurements of [v0.8.1](../../docs/development/milestones/milestone_0_8_1.md) and [v0.9.0](../../docs/development/milestones/milestone_0_9_0.md). It is not the installation procedure of a released station; that is [v0.14.0](../../docs/development/milestones/milestone_0_14_0.md).

## Before You Start

*   **Operating system:** `scripts/flash_station.py` writes *Raspberry Pi OS Lite (64-bit)*, the Debian 13 release, to a Raspberry Pi 5's NVMe over USB and gives the device a hostname, a user and your SSH public key. Its docstring lists the steps; it needs `rpiboot` on the control machine and no SD card. For a station that boots from a card, flash the card with Raspberry Pi Imager and enter the same three settings there.
*   **Control machine:** this checkout, Ansible, Podman with arm64 emulation (`qemu-user-static`), and SSH access to the station with that key. Key, port and host aliases come from the control machine's `~/.ssh/config`; the playbook's own `git push` and image transfer call `ssh` directly.
*   **Inventory:** copy `inventory.example.yml` to `inventory.yml` and enter the station's address and user.

## Install a Ref

```bash
ansible-playbook -i inventory.yml station.yml -e silvasonic_ref=884a607
```

The ref is resolved to a commit and pushed from this checkout straight to the station, so it need not exist on GitHub. The playbook then follows the README's quick start, `just setup` and `just start`, with one difference: the images are not built on the device.

Instead the control machine builds them for `linux/arm64` under emulation and streams them to the station (`podman save | gzip | ssh podman load`). On the laptop all images of `884a607` build in a few minutes; a Pi 4 with 4 GB would take much longer and risk swapping, and the build would write to the card under test beyond the images themselves. Everything of the build lives in `/var/tmp/silvasonic-pi4/` on the control machine: the commit's tree under `src/`, the log `build-<commit>.log`, and a Podman storage of its own, so the `localhost/silvasonic_*` images that every checkout there shares stay untouched. The storage holds files owned by sub-UIDs; remove it with `podman unshare rm -rf /var/tmp/silvasonic-pi4/storage`.

Every image is tagged with its commit, and `latest` is pointed at it on the station. A second run of the same ref finds the images there and neither builds nor transfers anything.

`just setup` prints the Gateway password once. The station keeps it in `~/silvasonic-setup.log`, readable by the station user only.

To measure another ref, run the playbook again with that ref. Recordings in `~/silvasonic-data` stay. The stack of the earlier ref keeps recording until the new one is ready to take over:

1.  The new ref's images are built and transferred. Nothing uses them yet.
2.  The new ref's migration step runs against the station database, from the new image, while the old stack still runs. The step takes the write lock and writes its own backup beside the database ([ADR-0039](../../docs/adr/0039-schema-migrations.md)).
3.  Only if the step ends with exit code 0 is the old stack stopped, the ref checked out, `latest` pointed at the new images and the stack started. With any other exit code the play fails, names the code and the step's output, and the station keeps running as it was.

A ref from before ADR-0039 has no migration step; the playbook skips step 2 for it.

If the play fails after it has stopped the old stack, the station records nothing until the play has run again: fix the cause and run the same command. What can fail without the stack is checked before the stop (images present, database migrated, commit fetched); `just setup` of the new ref, which needs the network and free space, is not.

### Start With an Empty Database

A database the new ref cannot migrate, such as one a development version wrote before the schema baseline, makes step 2 fail with exit code 6 (exit code 4 is a database newer than the ref). To start the ref with an empty database instead:

```bash
ansible-playbook -i inventory.yml station.yml -e silvasonic_ref=<ref> -e silvasonic_fresh_database=true
```

The stack is stopped, the database file and its `-wal` and `-shm` files are renamed to `silvasonic-replaced-<UTC time>.db…` in the same directory, and the new stack creates an empty database. The playbook never moves a database file without this switch. The recordings stay on disk, but the new database does not know them.

## Measure

On the station, from the checkout so that the script finds `.env`:

```bash
cd ~/silvasonic && ~/measure_station.py --duration 1800 --label recording-only
```

The script prints a summary and writes every sample to a JSON file in the current directory. `--help` lists its options, and its module docstring says what each number means.

Measure each ref twice: recording only, and recording with BirdNET analysing.

## What It Leaves Out

*   Quadlets, updates and rollback: the stack runs under `podman-compose`, as in development.
*   Anything that needs `sudo` after the first run. The packages, the `audio` group, the memory controller of cgroups (`cgroup_enable=memory` on the kernel command line) and lingering are set once; the group change and the command line reboot the station.
