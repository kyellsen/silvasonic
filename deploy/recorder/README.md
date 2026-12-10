# Native Rust Recorder Deployment (`silvasonic-recorder`)

> **Status:** `partial` (AS-IS: host systemd unit hardened per ADR-0020 and verified via `systemd-analyze verify`; TO-BE: Raspberry Pi 5 soak, reference comparison, and physical fault-injection verification per [ADR-0051 §4.2](../../docs/adr/0051-rust-recorder-and-flac-first-storage.md))
> **ADR:** [ADR-0051](../../docs/adr/0051-rust-recorder-and-flac-first-storage.md)

## Overview (AS-IS)

`silvasonic-recorder` is a single ~800 KB native ELF binary that captures directly from ALSA (`hw:X,0`), buffers 25 seconds of audio in a pre-allocated lock-free ring buffer, resamples the `processed` stream to 48 kHz via `libsoxr`, and writes sample-accurate lossless `.flac` segments directly via `libFLAC` (with `--format wav` / `SILVASONIC_RECORDER_FORMAT=wav` available for A/B testing).

## 1. Build the ARM64 Binary Locally (Workstation)

```bash
podman build --platform linux/arm64 \
  --output type=local,dest=.tmp/arm64-bin \
  -f deploy/recorder/Containerfile.arm64 .

file .tmp/arm64-bin/silvasonic-recorder
# Expected: ELF 64-bit LSB pie executable, ARM aarch64, dynamically linked ...
```

### Verify via QEMU before Copying to the Pi 5

```bash
podman run --rm --platform linux/arm64 \
  -v "$(pwd)/.tmp/arm64-bin/silvasonic-recorder:/usr/local/bin/silvasonic-recorder:ro,z" \
  docker.io/library/debian:trixie-slim \
  bash -c 'apt-get update -qq && apt-get install -y -qq libasound2t64 libflac14 libsoxr0 && /usr/local/bin/silvasonic-recorder --self-test'
```

## 2. Install on Raspberry Pi 5 (Debian Trixie / Pi OS 64-bit)

```bash
# On the Pi 5: install runtime shared libraries (no Python, no FFmpeg needed)
sudo apt-get update && sudo apt-get install -y --no-install-recommends \
  libasound2t64 libflac14 libsoxr0

# Copy binary and systemd template unit from workstation
scp .tmp/arm64-bin/silvasonic-recorder pi@<host>:/tmp/silvasonic-recorder
scp deploy/recorder/silvasonic-recorder@.service pi@<host>:/tmp/silvasonic-recorder@.service

# Install on Pi 5
sudo install -m 0755 /tmp/silvasonic-recorder /usr/local/bin/silvasonic-recorder
sudo install -m 0644 /tmp/silvasonic-recorder@.service /etc/systemd/system/silvasonic-recorder@.service
sudo systemctl daemon-reload
```

## 3. Configure and Start a Field-Test Instance

Create `/etc/silvasonic/recorder/ultramic.env`:

```ini
SILVASONIC_RECORDER_DEVICE=hw:1,0
SILVASONIC_RECORDER_WORKSPACE=/var/lib/silvasonic/recordings/ultramic_384_evo
SILVASONIC_RUNTIME_PATH=/run/silvasonic
SILVASONIC_RECORDER_PORT=9500
SILVASONIC_RECORDER_CONFIG_JSON={"audio":{"sample_rate_hz":384000,"channels":1,"sample_format":"S16LE"},"processing":{"gain_db":12.0,"chunk_frames":8192},"stream":{"raw_enabled":true,"processed_enabled":true,"segment_duration_s":10,"format":"flac"}}
```

Start and watch logs:

```bash
sudo systemctl enable --now silvasonic-recorder@ultramic.service
journalctl -u silvasonic-recorder@ultramic.service -f
curl -sS http://127.0.0.1:9500/healthy
```

## 4. Rollback (AS-IS)

To stop the host unit and switch back to the containerized Recorder:

```bash
sudo systemctl stop silvasonic-recorder@ultramic.service
```

Note: `.flac` files already written to `data/` require a FLAC-capable Processor/API/analyzer stack, and the legacy Python+FFmpeg fallback (`--entrypoint python ... -m silvasonic.recorder`) does not currently honour `capture_channels` for single-capsule stereo profiles such as `rode_nt_usb.yml` (see [ADR-0051 §2.3](../../docs/adr/0051-rust-recorder-and-flac-first-storage.md)).
