# ADR-0049: Reference Hardware, Storage Media and Platforms

> **Status:** Accepted • **Date:** 2026-12-06 • **Supersedes:** [ADR-0015](0015-nvme-only-storage.md) • **Answers:** [ADR-0040](0040-storage-classes.md) §2.6 (SD card, smallest RAM)

## 1. Context & Problem

[ADR-0015](0015-nvme-only-storage.md) made an NVMe SSD mandatory and forbade SD cards in production. [ADR-0040](0040-storage-classes.md) §2.6 left open whether a station may run from a card, and on how little RAM. A fleet of stations is cheaper on a card than on a HAT with an SSD. And a product that assumes one board and one storage device runs nowhere else.

**What a station writes (AS-IS, measured on the measurement device, [hardware](../hardware.md#measurement-device)).** The measurement device is a Raspberry Pi 5 with 8 GB and two microphones: an UltraMic at 384 kHz with a processed 48 kHz track, and a RØDE at 48 kHz stereo.

| | NVMe, settled | SD card, 2 h | SD card, 5 min |
| --- | --- | --- | --- |
| Written per day | 120 GB, 88 GB of it audio | 117 GB | 121 GB |
| Writes | — | 26 a second at 3.3 ms | 26 a second at 3.1 ms |
| Segments | 29 of 29 | 777 of 777 in each stream | 29 of 29 |

- With the bat worker writing clips, the card took 235 GB a day and 10.2 ms per write.
- About 29 to 33 GB a day are not audio: the database and its WAL, logs, containers.
- On the card's file system, the system and the images took 20 GB.
- Limited to 2 GB of RAM, the stack ran five minutes without a kill or a lost segment.
- All containers together held 684 MiB of private memory with two Recorders, BirdNET, the API and the Gateway.

**Audio per microphone class** (PCM, from the profiles; ADR-0040 §1):

| Microphone class | Streams | GB per day |
| --- | --- | --- |
| Ultrasonic, 384 kHz mono | raw + processed 48 kHz | 74.7 |
| Audible, 48 kHz mono | raw | 8.3 |
| Audible, 48 kHz stereo (the RØDE as recorded) | raw | 16.6 |

## 2. Decision

Decided by Kyell on 2026-12-06.

### 2.1 Two configurations

| | Reference station (default) | Larger configuration |
| --- | --- | --- |
| Board | Raspberry Pi 5, 4 GB | Raspberry Pi 5, 8 GB |
| Storage | 256 GB endurance SD card | NVMe SSD on a PCIe HAT |
| For | every station unless it needs more | testing, the prototype, stations with a high write load or many Recorders |

- The reference station is what a fleet is built from.
- The larger configuration is likely too expensive for a fleet. It is the bench, the prototype and the exception.
- Both media are supported by the same software (§2.4). Neither is a deviation that needs a decision.

### 2.2 How long a 256 GB card holds the audio

The ring buffer is the days of audio between the system's share and a Janitor threshold:

```
days = (threshold_percent × writable − system) / audio_per_day
```

- `writable` is the file system's `used + free` (ADR-0011, amended 2026-12-06).
- `system` is what the Janitor cannot free: the operating system, images, database and clips, 20 GB on the measurement device.
- A 256 GB card has about 234 GB of file system. At a 5 % root reserve, 222 GB of it are writable.

| Station | Medium | Audio per day | Days at 70 % (Housekeeping) | Days at 90 % (Panic) |
| --- | --- | --- | --- | --- |
| One 48 kHz mono microphone | 256 GB card | 8.3 GB | 16.3 | 21.7 |
| One 48 kHz stereo microphone | 256 GB card | 16.6 GB | 8.2 | 10.8 |
| Two 48 kHz mono microphones | 256 GB card | 16.6 GB | 8.2 | 10.8 |
| One ultrasonic microphone | 256 GB card | 74.7 GB | 1.8 | 2.4 |
| Ultrasonic + 48 kHz stereo (station 1) | 256 GB card | 91.3 GB | 1.5 | 2.0 |
| Ultrasonic + 48 kHz stereo (station 1) | 1 TB NVMe | 91.3 GB | 7.1 | 9.1 |

- **Audible microphones fit the reference station** with a week or more in the ring buffer.
- **The ultrasonic microphone is tight on a card.**
    - It has one and a half to two days before Housekeeping. Housekeeping deletes only what the archive holds or does not want (ADR-0040 §2.1).
    - So an archive that is down for a weekend sends a card station with an ultrasonic microphone into Panic. Panic deletes the oldest recordings regardless.
    - Leaving silent recordings out of the archive (ADR-0040 §2.2) does not change the local buffer.
- A station whose ring buffer would hold less than a week at Housekeeping is a station with a high write load, so **the larger configuration is recommended for an ultrasonic microphone**. On a card it is supported and runs, at the cost above.

### 2.3 Card wear: a known risk, the endurance card is its countermeasure

- **Cards wear out under sustained writes.** Most cards report no wear counter, so the wear cannot be watched the way an SSD's SMART value can.
- **The countermeasure is an endurance card**, made for continuous recording.
    - Card makers rate endurance in hours of video, not in bytes.
    - The SanDisk High Endurance 256 GB is rated for 20,000 hours of Full HD at 26 Mbit/s, about 234 TB written.

| Station | Written per day | Years of the rated 234 TB |
| --- | --- | --- |
| One 48 kHz mono microphone | 18 to 40 GB (8.3 GB audio plus an unmeasured share of the 29 to 33 GB of other writes) | 16 to 35 |
| Ultrasonic + 48 kHz stereo (station 1), measured | 117 to 121 GB | 5.3 |
| The same with the bat worker's clips, measured | 235 GB | 2.7 |

- **The years are an upper bound, not a promise.**
    - The rating assumes large sequential writes. A station makes 26 small writes a second, many of them synced, and a card may wear several times faster under that.
    - Each factor of that write amplification divides the years above. It is not measured.
- On these figures the endurance card is expected to suffice for audible stations.
- For an ultrasonic station on a card, wear is the second reason, after §2.2, to prefer the larger configuration.
- The bytes a station writes per day are measured where it runs (§4), so that a card's age can be counted against its rating.

### 2.4 One product on any ordinary Linux

**TO-BE.** Silvasonic runs on Debian, Ubuntu, Linux Mint, Fedora and comparable distributions, on arm64 and x86_64, on a Raspberry Pi 5, a workstation and ordinary computers. It runs from an SD card, an SSD or any local disk the operating system mounts. Nothing in the product may make one of these a requirement.

**AS-IS, what holds already:**

- The product code knows no device name and no board. Every service sees one workspace path (`SILVASONIC_WORKSPACE_PATH`), and the station database lives in it (ADR-0037).
- The Janitor's thresholds are shares of the writable space of that path's file system, whatever device carries it.
- The container images run on arm64 and x86_64.
- The stack is run by rootless Podman with podman-compose ([ADR-0004](0004-use-podman.md), [ADR-0007](0007-rootless-os-compliance.md)).
- It is used daily on Fedora Atomic (x86_64, the development workstation) and on Raspberry Pi OS, the Debian 13 release (arm64, the measurement device). No other distribution has been run.
- **One file system for workspace and database.** The operating system may sit on another device. A station that boots from its card and keeps its workspace on an NVMe works the same, and the writes of the operating system and of Podman's image store fall on the boot device.

**AS-IS, what is still bound to the Raspberry Pi or to Debian:**

- **The prototype playbook** (`deploy/prototype/`) installs on Raspberry Pi OS.
- **The flash script** (`scripts/flash_station.py`) writes Raspberry Pi OS to a Raspberry Pi 5's NVMe over USB. A card is flashed with Raspberry Pi Imager.
- **The read-only A/B operating system image** ([v0.14.0](../development/milestones/milestone_0_14_0.md), ADR-0044 to come) is planned for the Raspberry Pi 5. A station that boots from its card gets the image on its card.
- **The network helper** ([ADR-0048](0048-network-setup-wifi.md)) requires NetworkManager on the host.
- **The boot order.** The Raspberry Pi 5 boots from the card before the NVMe (`BOOT_ORDER=0xf461`). A station that boots from its NVMe has an empty card slot or a boot order the installer sets.

**TO-BE, not measured:**

- A run on Ubuntu, Linux Mint or Debian on x86_64.
- A run of hours on the reference station's 4 GB (§4).
- The Raspberry Pi 4.

## 3. Options Considered

* **NVMe only ([ADR-0015](0015-nvme-only-storage.md)):** Rejected. A station would need a HAT and an SSD for a load that a card carries, and a fleet would pay for it at every station.
* **A card for audible stations, an SSD required for ultrasonic:** Rejected as a rule. An ultrasonic microphone runs on a card, with the buffer and the wear of §2.2 and §2.3. The larger configuration is recommended for it, not required.
* **8 GB as the reference:** Rejected. The stack's measured memory is a fraction of 4 GB (§1), and a fleet pays for the difference at every station. Whether 4 GB holds every service's limit at once is the first thing measured on the reference station (§4).
* **Different Janitor rules per medium:** Rejected. The thresholds are shares of the writable space and scale with any medium.

## 4. Consequences

* **Positive:**
    * A station costs a Raspberry Pi 5 with 4 GB and a card; the HAT and the SSD are for the stations that need them.
    * One software for both media and any ordinary Linux machine; device and board knowledge stays in the installer layer.
* **Negative:**
    * Card wear is a known risk without a wear counter on most cards; an endurance card is the countermeasure, and its sufficiency is expected, not measured.
    * An ultrasonic microphone on a card has under two days before Housekeeping and loses data in an archive outage of a weekend.
    * The installer layer has to write to a card as well as to an NVMe.
* **To be measured on the reference station** (the second station, a Raspberry Pi 5 with 4 GB, one 48 kHz microphone, expected around 2026-12-15), at least 24 hours:
    * memory per container (`memory.peak` of each cgroup), memory pressure, swap and any kill by the kernel, while the analysis catches up on a backlog;
    * write latency per hour, highest and 99.9th percentile, and any gap in the segments;
    * the cost of the sync per segment;
    * the bytes written per day.
    * Then a full card: Housekeeping, Defensive and Panic in turn, and the Recorder at `ENOSPC`.
* **Changed with this decision:**
    * ADR-0015 is superseded.
    * ADR-0040 §2.6 points here.
    * [hardware](../hardware.md) states the two configurations.
    * The glossary and ROADMAP's pending decisions follow.
