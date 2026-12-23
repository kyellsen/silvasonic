# Silvasonic A/B Slot Image Build

> **Status:** AS-IS (builder, specification, static checks, VM recipe, and manual `arm64` workflow implemented by package AB1; live package lock population and VM boot wait for the directing session and AB3).
> **Specification:** [ADR-0044 §5](../../docs/adr/0044-rollout-and-updates.md#5-amendment-2026-12-22-the-first-station-on-ab-slots) (§5.2, §5.3, §5.7 cases 1–2, §5.8 AB1).

## Overview (AS-IS)

`scripts/build_image.py` builds the three immutable artefacts of one A/B station slot from `deploy/image/**` and one Stage 2 release bundle (`.tar.zst`):

- `boot.img` — FAT32 image (fits the 512 MiB `boot-a` / `boot-b` partition) holding `config.txt`, `cmdline-a.txt`, `cmdline-b.txt`, and the architecture's kernel, initramfs, and firmware/device trees.
- `root.img` — ext4 image (fits the 12 GiB `root-a` / `root-b` partition; fails above the 6 GiB A-3 limit) holding the pinned Debian 13 root, the release installed via `install.py --root` with a fixed `/opt/silvasonic/current` symlink, the derived `/etc/fstab` and mount-dependency drop-ins, masked/enabled units, and empty mountpoints.
- `image-manifest.json` — architecture, platform, release ID, sizes, SHA-256 digests, package count, and lock digest.

### Why a Rootless Container (AS-IS)

The builder requires **no root on the host** and contacts **only** the two archives named in ADR-0044 §5.3 (`deb.debian.org`, plus `archive.raspberrypi.com` for `arm64`) — no `docker.io` base image is pulled and no unlogged `apt-get` runs inside a container build. On the host, `ArchiveFetcher` fetches fresh signed `InRelease` metadata (checking `gpgv` signatures and `Valid-Until`), resolves both the builder container's Debian 13 tools (`BUILDER_PACKAGES`) and the target slot root's packages into `deploy/image/packages.lock`, logs `download: host=<host> size=<bytes> url=<url>` for every download, and caches every verified `.deb` under `--cache-dir`. It then unpacks the locked builder `.deb` files into a local tarball, imports `localhost/silvasonic-image-builder:trixie` via `podman import` (or `docker import`, zero network), and runs root assembly, fixed `systemd-sysusers`, `install.py --root`, `chroot` `systemd-fstab-generator`, `mke2fs -d`, and `mkfs.vfat`/`mcopy` inside that rootless container with `--network=none` and `--user=0:0`.

A rootless container imported from locked Debian 13 `.deb` files was chosen over a bare host `unshare` namespace because:

1. Workstations running Fedora/Aurora do not ship Debian's `dpkg` or `mmdebstrap`, whereas the imported Debian 13 builder container provides exact target tooling on both Fedora workstations and `ubuntu-24.04-arm` runners without pulling from a third host.
2. Container UID/GID namespace mapping lets `mke2fs -t ext4 -d` write exact numeric UIDs/GIDs (`0`, `450`, `451`, `452`, `453`, `1000`) directly into `root.img` without host root or loop mounts.
3. Passing `--network=none` to the container (and using `import` rather than `build`) guarantees that every downloaded byte passes through `ArchiveFetcher`'s two-archive allow-list, redirect guard, GPG check, and size log.

## Architecture Differences (AS-IS)

Both architectures build the exact same root filesystem, persistence table, static checks, and `boot.img` / `root.img` layout. Everything that differs between `arm64` and `amd64` lives in one short table (`ARCH_PROFILES` in `scripts/build_image.py`):

| Setting | `arm64` (Raspberry Pi 5 station) | `amd64` (Station VM) |
| --- | --- | --- |
| Platform | `rpi5-arm64` | `vm-amd64` |
| Archives | `deb.debian.org`, `archive.raspberrypi.com` | `deb.debian.org` |
| Extra packages | `linux-image-rpi-2712`, `raspi-firmware`, `rpi-eeprom`, `firmware-brcm80211` | `linux-image-amd64` |
| Boot tree kind | `rpi5` (Pi 5 firmware, `bcm2712*.dtb`, `overlays/*.dtbo`, `kernel_2712.img`, `initramfs_2712`) | `vm-debian` (`vmlinuz`, `initrd.img`) |
| Kernel consoles | `console=serial0,115200 console=tty1` | `console=ttyS0,115200 console=tty0` |

## Package List, Lock, and Offline Cache (AS-IS)

- **Common packages:** `deploy/image/packages.txt`
- **Lock file:** `deploy/image/packages.lock` (records `name`, `version`, `arch`, `archive`, `filename`, `size`, and `sha256` per architecture).
- **Strict lock check:** a build without `--update-lock` fails immediately and prints every added, removed, or changed package whenever the resolved set differs from `deploy/image/packages.lock`.
- **Updating the lock:** `--update-lock` resolves against the signed archives, writes a new `deploy/image/packages.lock` and stops. No image is built from a lock that is not committed.
- **Allowed archives:** strictly `deb.debian.org` (Debian 13 `trixie`, `trixie-updates`, `trixie-security`) and `archive.raspberrypi.com` (`trixie`, `arm64` only). Every network download prints `download: host=<host> size=<bytes> url=<url>`.
- **Offline rebuilds:** once `--cache-dir` holds the verified `.deb` files matching `packages.lock`, pass `--offline` to build with zero network requests. Without the flag a build asks the archives again and fails when they have moved on from the lock.
- **A faster mirror:** `--debian-mirror http://ftp.nl.debian.org/debian` is asked first for files whose SHA-256 the signed metadata or the lock already names. The metadata itself, and every file the mirror lacks or has with other content, comes from `deb.debian.org`.

## Persistence Single Source of Truth (AS-IS)

`deploy/image/persistence.tsv` has one line for every row of ADR-0044 §5.2 and §5.3. From it, `scripts/build_image.py` derives:

1. `/etc/fstab` (`PARTLABEL=data /data ext4 ...`, volatile `tmpfs` mounts `/tmp`, `/var/tmp`, `/var/log`, `/var/cache`, `/var/spool`, and every bind mount with `nofail,x-systemd.before=local-fs.target,x-systemd.requires-mounts-for=/data`).
2. `etc/systemd/system/<unit>.d/10-silvasonic-mounts.conf` drop-ins adding `RequiresMountsFor=` for every host unit with a persistent path.
3. Empty mountpoint directories inside `root.img` and the `/data` directory hierarchy + `/etc/machine-id` seeding helper.

Any path not listed as persistent in `deploy/image/persistence.tsv` is volatile.

## Building the VM Image Locally (AS-IS)

> **Prerequisite (ADR-0044 §5.8 P6b):** The Stage 2 release bundle passed to `--bundle` must include package **P6b** (workers' memory class at boot). Before P6b lands, `install.py --root` refuses to install into a root that has no `/proc/meminfo`.

Prerequisites: a P6b-capable Stage 2 `amd64` release bundle (`just release-local --stage 2 --build-venv` or an existing `.tar.zst`), and rootless `podman` (or `docker`).

1. Only when `packages.txt` changed or the archives have moved on: write the lock, review `git diff deploy/image/packages.lock` and commit it.

```bash
just image-vm --update-lock
```

2. Build. The first build fills `.tmp/image-cache`; later ones take `--offline`.

```bash
just image-vm --bundle .tmp/releases/silvasonic-*-linux-amd64.tar.zst
```

Outputs are written to `.tmp/images/vm/` (`boot.img`, `root.img`, `image-manifest.json`), and both image sizes are printed against the 512 MiB boot partition and 6 GiB A-3 root cap.

## Building the Raspberry Pi 5 (`arm64`) Image (AS-IS)

> **Prerequisites:** Both archive keyrings (`deploy/image/keyrings/debian-archive-keyring.gpg` and `deploy/image/keyrings/raspberrypi-archive-keyring.gpg`) committed in the repo, and a P6b-capable `arm64` Stage 2 bundle from `stage2-bundle.yml`.

Because `install.py --root` runs target binaries inside the root, `arm64` images are built natively on `ubuntu-24.04-arm` via the manual workflow `.github/workflows/station-image.yml` (artifact names carry the checked-out commit SHA from `git rev-parse HEAD`):

```bash
gh workflow run station-image.yml -f ref=main -f bundle_run_id=<stage2-bundle-run-id>
gh run download <image-run-id> -n silvasonic-image-<built-commit-sha>-arm64 -D .tmp/images/arm64
```

## Booting and Verifying in the Station VM (TO-BE — AB3)

Once package AB3 (`tests/vm/`) lands, the directing session boots `.tmp/images/vm/{boot.img,root.img}` on the six-partition VM disk with the stand-in boot loader to verify ADR-0044 §5.7 cases 1 and 2:

1. Case 1: read-only root boot with zero failed units, zero `Read-only file system` journal lines, memory cgroup controller active, fixed account UIDs/GIDs, empty mount points under `/etc/silvasonic` and `/var/lib/silvasonic`, and no installer records.
2. Case 2: every persistent row of `deploy/image/persistence.tsv` survives a slot switch from `slot-a` to `slot-b`, including one SSH login (`station`), shared host keys, Wi-Fi profile/country, `/etc/machine-id`, and one station identifier.
