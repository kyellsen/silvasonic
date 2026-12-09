# Native Rust Recorder Deployment (`silvasonic-recorder`)

> **Status:** `partial` (AS-IS: ready for 2 h Raspberry Pi 5 verification + workstation RØDE hot-plug test; TO-BE: promptly replaces containerized Python+FFmpeg Recorder once verification passes)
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

## 4. Instant Rollback (10 Seconds)

If any issue appears during the field soak:

```bash
sudo systemctl stop silvasonic-recorder@ultramic.service
# Re-enable the containerized Recorder (or switch back to Python+FFmpeg fallback):
# podman run ... --entrypoint python localhost/silvasonic_recorder:latest -m silvasonic.recorder
```
