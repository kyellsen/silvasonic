# Rootless Debian 13 builder image for scripts/build_image.py (ADR-0044 §5.3, AB1).
#
# Uses the exact pinned Debian 13 slim digest shared with stage2-bundle.yml and
# Containerfile.box. Built once locally and then run with --network=none and
# --user=0:0 so root assembly, fixed sysusers, install.py --root, fstab
# generator checks, and FAT32/ext4 image packing run offline without host root.
FROM docker.io/library/debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update -qq \
    && apt-get install -y -qq --no-install-recommends \
        debian-archive-keyring \
        dosfstools \
        e2fsprogs \
        gpgv \
        mtools \
        python3 \
        systemd \
        zstd \
    && rm -rf /var/lib/apt/lists/*
