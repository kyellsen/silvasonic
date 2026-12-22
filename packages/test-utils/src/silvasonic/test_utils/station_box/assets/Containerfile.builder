# Debian 13 (Trixie) Stage 2 release bundle builder image.
# Uses the exact multi-arch index digest pinned in .github/workflows/stage2-bundle.yml
# and the pinned multi-arch uv image matching services/*/Containerfile.
FROM docker.io/library/rust:1.100-slim-trixie@sha256:391b75c3f92c9be38199a8c5b93a4e05394f1b33e288aac99f327706f918a578

COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update -qq \
    && apt-get install -y -qq --no-install-recommends \
        binutils \
        ca-certificates \
        curl \
        git \
        libasound2-dev \
        libflac-dev \
        libsoxr-dev \
        pkg-config \
        python3 \
        tzdata \
        zstd \
    && rm -rf /var/lib/apt/lists/*
