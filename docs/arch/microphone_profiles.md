# Microphone Profiles

> **Status:** Normative (Mandatory) · **Scope:** Audio Hardware Configuration

## Overview

The `microphone_profiles` table stores hardware-specific configuration for each supported microphone type. Profiles are referenced by the `microphones` table and written into atomic native Recorder config files (`<data_root>/config/recorder/<instance_id>.json`, [recorder-config](contracts/recorder_config.md)).

For the database schema, see:
- SQLAlchemy Model: [`profiles.py`](https://github.com/kyellsen/silvasonic/blob/main/packages/core/src/silvasonic/core/database/models/profiles.py)
- Microphone FK: [`system.py`](https://github.com/kyellsen/silvasonic/blob/main/packages/core/src/silvasonic/core/database/models/system.py) — `microphones.profile_slug → microphone_profiles.slug`

---

## YAML Profile Format

System profiles are maintained as YAML files in `config/profiles/` and seeded into the database by the Controller's `ProfileBootstrapper` on every startup (see [ADR-0016](../adr/0016-hybrid-yaml-db-profiles.md)).

```yaml
---
schema_version: "2.0"
slug: ultramic_384_evo               # Unique identifier (primary key)
name: Dodotronic Ultramic 384 EVO    # Human-readable name
description: High-performance ultrasonic microphone for bioacoustics.
manufacturer: Dodotronic
model: Ultramic 384 EVO

audio:
  sample_rate_hz: 384000             # Hardware native sample rate (Hz)
  channels: 1                        # Number of audio channels
  sample_format: S16LE               # Sample format (S16LE, S24LE, S32LE)
  match:                             # ← MatchCriteria for auto-detection
    usb_vendor_id: "0869"            # USB Vendor ID (stable, never changes)
    usb_product_id: "0389"           # USB Product ID
    alsa_name_contains: "ultramic"   # Case-insensitive ALSA card name substring

processing:
  gain_db: 12.0                      # Software gain in dB
  chunk_frames: 8192                 # Buffer chunk size in frames
  highpass_filter_hz: 1000.0         # High-pass filter cutoff (Hz)

stream:
  raw_enabled: true                  # Archive full native sample rate
  processed_enabled: true            # Downsample to 48kHz for analysis; false only at sample_rate_hz 48000
  live_stream_enabled: false         # Icecast Opus stream (v1.1.0) — set true when available
  segment_duration_s: 15             # Profile-specific override; system default is 10s
```

---

## Match Criteria

The `match` block inside `audio` defines how the Controller matches a physically connected USB device to this profile.

### Matching Fields

| Field                | Source                    | Stability                   | Purpose                                   |
| -------------------- | ------------------------- | --------------------------- | ----------------------------------------- |
| `usb_vendor_id`      | `sysfs` → `idVendor`   | ✅ Registered, never changes | Primary identification                    |
| `usb_product_id`     | `sysfs` → `idProduct`  | ✅ Registered, never changes | Together with vendor = unique device type |
| `alsa_name_contains` | `/proc/asound/cards`      | ⚠️ May vary between kernels  | Fallback / secondary confirmation         |

### Matching Algorithm

The Controller evaluates all profiles against a newly detected USB device and assigns a **match score**:

| Score   | Condition                                            | Action                                                              |
| ------- | ---------------------------------------------------- | ------------------------------------------------------------------- |
| **100** | `usb_vendor_id` AND `usb_product_id` both match      | Auto-Enrollment (if `auto_enrollment` is `true` in the `recording` settings section) |
| **50**  | Only `alsa_name_contains` matches (case-insensitive) | Suggestion — user confirms in Web-Interface                         |
| **0**   | No match                                             | v0.3.0: Microphone stays `pending`. v0.4.0+: Auto-assign `generic_usb` fallback profile |

If multiple profiles match with the same score, the device remains `pending` (ambiguous match — user decides).

> [!NOTE]
> Starting with v0.4.0, a **`generic_usb`** seed profile (48 kHz, 1 ch, S16LE, no processing) ensures that
> unknown microphones can record immediately with safe defaults. Users can switch to a better profile via the Web-Interface (v0.9.0+).

### Finding USB Vendor/Product IDs

To create a profile for new hardware, connect the microphone and run:

```bash
# On the host (or inside Controller container)
lsusb
# Example output: Bus 001 Device 005: ID 0869:0389 Dodotronic Ultramic 384 EVO

# Or via sysfs (direct read, no external dependencies):
python3 -c "
from pathlib import Path
import os
for card in sorted(Path('/sys/class/sound').glob('card*')):
    real = card.resolve()
    cur = real
    while cur != cur.parent:
        sub = cur / 'subsystem'
        if sub.is_symlink() and Path(os.readlink(sub)).name == 'usb':
            uevent = (cur / 'uevent').read_text()
            if 'DEVTYPE=usb_device' in uevent:
                vid = (cur / 'idVendor').read_text().strip()
                pid = (cur / 'idProduct').read_text().strip()
                prod = (cur / 'product').read_text().strip() if (cur / 'product').exists() else '?'
                print(f'{vid}:{pid} — {prod}')
                break
        cur = cur.parent
"
```

---

## Detection Strategy: Polling (not Event-Based)

Silvasonic uses **1-second polling** (`/proc/asound/cards` + sysfs) to detect USB device changes. This is an intentional design decision:

| Approach | Pros | Cons |
| --- | --- | --- |
| **Polling (chosen)** | Simple, robust, works in rootless Podman without udev access, no external dependencies | ~1s detection latency (acceptable) |
| Event-based (`pyudev`) | Instant detection | Requires udev socket access in container, additional C dependency, complex lifecycle management |

> [!IMPORTANT]
> Event-based detection (e.g., `pyudev.Monitor`) is **explicitly not planned**. Polling is simpler, container-friendly,
> and the 1-second latency is imperceptible for the use case. See [ADR-0016 §4](../adr/0016-hybrid-yaml-db-profiles.md).

---

## Profile Lifecycle

| Phase                       | Actor                              | How                                                                             |
| --------------------------- | ---------------------------------- | ------------------------------------------------------------------------------- |
| **System Profile creation** | Developer                          | Adds YAML file to `config/profiles/`                                            |
| **Seed into DB**            | Controller (ProfileBootstrapper)   | Inserts on startup (`built_in=true`). Skips if slug already exists — user profiles are never overwritten |
| **User Profile creation**   | User (Web-Interface)               | CRUD via Web-Interface → DB (`built_in=false`). Never overwritten by seed      |
| **Profile assignment**      | Controller (auto) or User (manual) | Microphone enrollment via `microphones.profile_slug` FK |
| **Profile injection**       | Controller                         | Atomic JSON file `<data_root>/config/recorder/<instance_id>.json` (`contracts/recorder-config`) watched by `silvasonic-recorder@<instance_id>.service` |

---

## Seeded Profiles & Verification Status (AS-IS)

Profiles live in `config/profiles/` and are seeded at Controller startup. Only devices marked **Bench-tested** have been verified against real hardware and `/proc/asound/cardX/stream0`; all others remain unverified until first attach.

| Microphone / Interface | Profile Slug | USB VID:PID | Match Score | Native Sample Rate | Status |
| --- | --- | --- | --- | --- | --- |
| Dodotronic Ultramic 384 EVO | `ultramic_384_evo` | `0869:0389` | 100 | 384 kHz (1 ch, S16LE) | ✅ Bench-tested |
| RØDE NT-USB | `rode_nt_usb` | `19f7:0003` | 100 | 48 kHz (2 ch, S16LE) | ✅ Bench-tested |
| Dodotronic Ultramic 250K | `ultramic_250k` | `0869:0306` | 100 | 250 kHz (1 ch, S16LE) | ⏳ Seeded (untested) |
| Dodotronic Ultramic 192K / EVO | `ultramic_192k` | `0869:0308` | 100 | 192 kHz (1 ch, S16LE) | ⏳ Seeded (untested) |
| AudioMoth USB Microphone | `audiomoth_usb` | `16d0:06f3` | 100 | 384 kHz (1 ch, S16LE) | ⏳ Seeded (untested) |
| Pettersson M500-384 | `pettersson_m500` | `287d:0250` | 100 | 384 kHz (1 ch, S16LE) | ⏳ Seeded (untested) |
| Behringer U-Phoria (generic) | `behringer_uphoria` | `1397:*` (ALSA `"UMC"`) | 50 | 48 kHz (2 ch, S16LE) | ⏳ Seeded (untested) |
| Focusrite Scarlett (generic) | `focusrite_scarlett` | `1235:*` (ALSA `"Scarlett"`) | 50 | 48 kHz (2 ch, S16LE) | ⏳ Seeded (untested) |
| Generic USB Microphone | `generic_usb` | *(fallback)* | 0 | 48 kHz (1 ch, S16LE) | ✅ Fallback active |

> [!NOTE]
> **Adding new USB audio interfaces / 24-bit devices:** Always inspect `cat /proc/asound/cardX/stream0` on the real hardware before adding a Score-100 profile. Many 24-bit UAC2 interfaces (e.g., RØDE AI-Micro, Behringer UMC202HD, Focusrite Scarlett) expose `S24_3LE` or fixed stereo capture on `hw:N,0`, whereas the Recorder currently maps only `S16LE`, `S24LE` (`s32`), and `S32LE`. Cheap generic USB adapters (e.g., C-Media / UGREEN / Boya) share chip VID:PIDs across unrelated devices and stay on `generic_usb`.

---

## Pydantic Schema

The `MatchCriteria` model is defined in [`microphones.py`](https://github.com/kyellsen/silvasonic/blob/main/packages/core/src/silvasonic/core/schemas/microphones.py):

```python
class MatchCriteria(BaseModel):
    """How to match a USB device to this profile."""

    usb_vendor_id: str | None = None
    usb_product_id: str | None = None
    alsa_name_contains: str | None = None
```

This is nested inside `AudioConfig.match` and stored as part of the profile's `config` JSONB column.

---

## References

- [ADR-0016: Hybrid YAML/DB Profile Management](../adr/0016-hybrid-yaml-db-profiles.md) — Seed vs. runtime, bootstrapper
- [ADR-0011: Audio Recording Strategy](../adr/0011-audio-recording-strategy.md) — Dual Stream Architecture
- [Controller README §Profile Matching](https://github.com/kyellsen/silvasonic/blob/main/services/controller/README.md) — Matching algorithm, auto-enrollment
- [Glossary — Microphone Profile](../glossary.md) — Canonical definition
