# Hardware Specifications

> **Status:** Implemented · **Tier:** Hardware

This document defines the recommended hardware platforms and peripherals for the Silvasonic recording station.

## Compute & Storage Classifications

Two configurations, decided on 2026-12-06 ([ADR-0049](adr/0049-reference-hardware-media-and-platforms.md)). Both run the same software; neither is a deviation.

### Reference Station (Default)

What a station and a fleet are built from.

*   **SBC:** Raspberry Pi 5
*   **RAM:** 4 GB
*   **Storage:** 256 GB endurance SD card
*   **Cooling:** Active Cooler
*   **Power:** Official 27W USB-C Power Supply

A 256 GB card holds 16 days of one 48 kHz mono microphone at the Housekeeping threshold, eight of a stereo one or of two mono ones, and under two of an ultrasonic microphone ([ADR-0049](adr/0049-reference-hardware-media-and-platforms.md) §2.2). Card wear is a known risk; the endurance card is its countermeasure (§2.3 there). That 4 GB holds every service at once is to be measured on the second station.

### Larger Configuration

For testing, the prototype, and stations with a high write load or many Recorders, an ultrasonic microphone among them. Likely too expensive for a fleet.

*   **SBC:** Raspberry Pi 5
*   **RAM:** 8 GB
*   **Storage:** M.2 NVMe SSD (Gen 2 is many times what a station writes) on a PCIe HAT
*   **Cooling:** Active Cooler (Mandatory)
*   **Power:** Official 27W USB-C Power Supply, or PoE+ through a HAT that carries the NVMe too (the measurement device's, [measured below](#measurement-device))

### Other Computers

The product is to run on Debian, Ubuntu, Linux Mint, Fedora and comparable distributions, on arm64 and x86_64, from any local disk ([ADR-0049](adr/0049-reference-hardware-media-and-platforms.md) §2.4). Run so far: Fedora Atomic on x86_64 (the development workstation) and Raspberry Pi OS on the Raspberry Pi 5. The Raspberry Pi 4 is not tested.

---

## Storage Media

Silvasonic runs from an SD card or an SSD, by the same rules ([ADR-0049](adr/0049-reference-hardware-media-and-platforms.md)):

1.  **Workspace and database on one file system.** Everything a station keeps lives under `SILVASONIC_WORKSPACE_PATH`; the Janitor's thresholds are shares of that file system's writable space, whatever device carries it.
2.  **One boot medium.** The Raspberry Pi 5 boots from the card before the NVMe (`BOOT_ORDER=0xf461`): a station that boots from its NVMe has an empty card slot or a boot order set by the installer.
3.  **Installation.** The flash script writes Raspberry Pi OS to a Raspberry Pi 5's NVMe over USB with `rpiboot`; a card is flashed with Raspberry Pi Imager ([prototype station](https://github.com/kyellsen/silvasonic/blob/main/deploy/prototype/README.md)). The image of [v0.14.0](development/milestones/milestone_0_14_0.md) goes onto the boot medium, card or NVMe.

---

## Measurement Device

> **Status:** AS-IS — installed over USB, read and first measured on 2026-12-05, on the USB-C supply; on PoE alone now, last measured on 2026-12-30. Five-minute runs from the NVMe, and from an SD card five-minute runs and one of two hours; nothing with the case closed for hours.

The one device the hardware measurements of v0.8.1, v0.9.0, v0.13.0 and v0.14.0 run on. It runs stock Raspberry Pi OS Lite (Debian 13, kernel 6.18) from the NVMe until the station image of v0.14.0 exists.

| Part | Model | Read on 2026-12-05 | Still open |
| --- | --- | --- | --- |
| Board | Raspberry Pi 5, 8 GB, revision 1.1 (`d04171`) | Boots from the NVMe with the factory boot order (`BOOT_ORDER=0xf461`: SD card, then NVMe) and an empty card slot. Bootloader release of 2026-09-25, since updated to 2026-12-02. | — |
| HAT | GeeekPi P33, M.2 NVMe (M-key, 2230 to 2280) with PoE+ (802.3at, up to 25.5 W at the switch) | The PCIe link comes up without an entry in `config.txt`. The HAT has no ID EEPROM (no `hat` node in the device tree). | The current the USB ports really get on PoE: the firmware assumes a 3 A supply there and does not enable the full USB current (`usb_max_current_enable` off), which one ultrasonic microphone does not need |
| SSD | Samsung SSD 990, 1 TB (MZ-V9V1T0BW), firmware `0B2QLXL7` | One lane at 5 GT/s (Gen 2); 463 MB/s sequential read; 37 °C idle. The controller reports as Samsung BM9C1 (PCI `144d:a80f`), which the PCI ID list names a DRAM-less QLC drive; it uses a 32 MiB host memory buffer. | Rated write endurance against a station's write volume; temperature and power draw while recording. Gen 3 is not planned: Gen 2 is many times what a station writes. |
| Cooling | Raspberry Pi Active Cooler, under the HAT, in GeeekPi's aluminium case | Fan on the board's header: off at 44 °C idle, 2300 rpm at the lowest step, 6900 rpm at full when first read, 8400 rpm under the load of the later runs. | Temperature under analysis load with the case closed |
| Power | Raspberry Pi 27 W USB-C Power Supply for the bench; PoE+ in the field | On the USB-C supply: 5 A negotiated, 5.13 V at the board, `get_throttled` `0x0`, full USB current enabled. On PoE alone, one ultrasonic microphone recording (2026-12-30): 3 A reported, which is the firmware's assumption without a USB-C supply and no fault; 5.15 V at the board; `get_throttled` `0x0` over more than five days, two runs of 30 s full load included. | More than one microphone on PoE; PoE with the case closed for hours |

The hardware check a new station runs at its first boot ([provisioning](deployment/provisioning.md)) ran on this device by hand on 2026-12-30, on PoE, beside a recording Recorder: every check `ok` in 42 s, at most 292 MiB of memory, 58 °C before and 74 °C at the peak of the 30 s full load, fan 9960 rpm at its highest step, NVMe 217 MiB/s written and 361 MiB/s read back. The Recorder lost no frame and did not restart. Not yet run on real hardware: a 4 GB board, an SD card, the first boot itself, and a check that fails.

Two things the stock operating system does differently from what the stack expects; the [prototype playbook](https://github.com/kyellsen/silvasonic/blob/main/deploy/prototype/README.md) and the measurement script handle both:

*   The memory controller of cgroups is off (`cgroup_disable=memory` on the kernel command line). Container memory limits ([ADR-0020](adr/0020-resource-limits-qos.md)) and the measurement of memory per container need it on.
*   `vcgencmd` answers only to root.

First runs of the stack on 2026-12-05, two microphones (UltraMic 384K EVO at 384 kHz, RØDE NT-USB at 48 kHz) and BirdNET analysing. Five minutes right after the start, and five minutes 45 minutes later:

| | After the start | Settled |
| --- | --- | --- |
| Recording | 30 of 30 segments in each of the three streams, no gap, no Recorder restart | 29 of 29, no gap, no restart |
| CPU | 59 % of all four cores: the Controller at 95 % of one core, Podman's API service at about as much | 7 % of all four cores: BirdNET 10 % of one core, both Recorders 6 %, the Controller 3 % |
| Memory | 596 MiB private in all containers; 6.6 GB of 8 GB never used | the same |
| Temperature | 67 °C peak, fan at full speed, `get_throttled` `0x0` | 57 °C peak, fan at 3800 rpm, `0x0` |
| Storage | 115 GB written per day, 91 GB of it audio | 120 GB per day, 88 GB of it audio |

The load after the start lasted about 25 minutes and ended by itself while the Controller kept reconciling once a second. It came back after each later start and once 70 minutes into a run. Its cause was the Controller's log forwarder: it reopened each container's log stream about 120 times a second, each time from the first line. With one stream held open per container (`91f7c8e`) the load is gone; the runs from the SD card below show both states.

Limited to 2 GB of RAM (`mem=2G` on the kernel command line), the same stack ran for five minutes beside a process holding 240 MiB, the size third parties report for one checkpoint of the bat model: 720 MiB stayed available, 76 MiB went to compressed swap, the kernel killed nothing, and all 29 segments of each stream were written. A run of hours, the real bat model and BirdNET+ V3.0 are not measured.

*(Note 2026-12-29, [ADR-0046 §6](adr/0046-permissive-analysis-models.md), [ADR-0020 §2.1](adr/0020-resource-limits-qos.md): BirdNET+ V3.0 is now the only bird model, with `auto` as default; on a native 4 GB Pi 5, `silvasonic-birdnet.service` ships `MemoryHigh=640M` / `MemoryMax=768M` so `auto` runs BNL (estimated from x86_64; measurement on a 4 GB board remains open), and the native 4 GB steady-state cap is 2720 MiB. The 2026-12-05 figures above predate the retirement of the earlier bird model.)*

The device takes its installation over USB from a laptop's USB-C port with HAT, SSD and fan attached. One of two attempts stopped while the Pi loaded its boot files and went through after reconnecting.

The bench runs on the USB-C supply or on PoE, never on both at once.

### Runs From an SD Card

> **Status:** AS-IS — measured on 2026-12-05, indoors at a quiet desk, on the USB-C supply. One card, one evening; nothing about how long a card lasts.

A SanDisk 128 GB endurance card (card name `SN128`, made 10/2025, running at UHS-I SDR104) was written from the running NVMe system over SSH and booted with the factory boot order; the NVMe stayed plugged in and unmounted. The same stack, the same two microphones, BirdNET analysing. [ADR-0040](adr/0040-storage-classes.md) §2.6 and [ADR-0049](adr/0049-reference-hardware-media-and-platforms.md) decided from these figures.

| | Two hours, log forwarder as it was | Five minutes, log forwarder fixed (`b042f41`) |
| --- | --- | --- |
| Recording | 777 of 777 segments in each of the three streams, no gap, no Recorder restart | 29 of 29, no gap, no restart |
| CPU | 42 % of all four cores: the Controller at 70 % of one core | 8 % of all four cores: BirdNET 12 % of one core, both Recorders 9 %, the Controller 3 % |
| Memory | 611 MiB private in all containers | 684 MiB, with the API and the Gateway added |
| Temperature | 68 °C peak, `get_throttled` `0x0` | 59 °C peak, fan at 4000 rpm, `0x0` |
| Storage | 117 GB written per day, 26 writes a second at 3.3 ms each | 121 GB per day, 26 writes a second at 3.1 ms each |

What else that evening showed:

*   **Backlog after a fresh database.** Started with an empty database beside 2661 recordings on disk, the Processor registered all of them within about 90 seconds, each with the start time its file name carries (400 of 400 sampled). BirdNET analysed them in 26 minutes, about 118 recordings a minute on one core at 187 MB, while both Recorders wrote 29 of 29 segments.
*   **Unplugging the microphones.** Both were unplugged for 13 minutes and plugged back into the same ports. Each Recorder restarted within about a second and wrote its first segment after three; the ALSA card numbers had swapped, and the Recorders followed.
*   **The Janitor on a full card.** Filled with placeholder files to 73 %, Housekeeping deleted 50 recordings a minute without an error; at 91 %, Panic deleted every recording older than a minute. The Defensive stage is not tested. [ADR-0040](adr/0040-storage-classes.md) §2.1 draws the conclusion.
*   **FLAC.** Encoded at FLAC level 5 (the default compression level used by the native Recorder under [ADR-0051](adr/0051-rust-recorder-and-flac-first-storage.md)), the evening's recordings took 48 % of the WAV size at 384 kHz and 15 % at 48 kHz. The room was quiet; outdoors the share is higher and not measured.
*   **The bat model.** In the `bats` image of `b042f41` the golden recording gives the reference logits within 4.6e-6 (allowed: 1e-3) and the expected species in two of two windows; the model loads in 0.4 s and one window takes 0.27 s on one core. OpenBLAS selects its `cortexa57` kernel. Digital silence gives a level of exactly −120.0 dB in every frame.
*   **The bat service, seven minutes.** Switched on through the Station API (`PATCH /api/v1/modules/bats`), the Controller started the worker within five seconds. Under full load it held 346 MiB of private memory, 358 MiB at most, inside its limit of 512 MiB: the page cache filled the limit, the kernel killed nothing and nothing went to swap. One 10 s recording took 2.7 to 3.0 s on one core, 22 recordings a minute. Beside it both Recorders wrote 29 of 29 segments and BirdNET kept pace; the device peaked at 65 °C with the fan at 6400 rpm. Two findings ended the run, and the service stays off on every station until both are settled:
    *   **The trigger fired on the room.** In 155 recordings from the desk, 16 to 19 of 19 windows were active (activity 22 to 41 dB above the noise floor), and the model reported 406 passes: 356 *Pipistrellus kuhlii* at a mean confidence of 0.72 and up to 0.97, 24 *Tadarida teniotis* up to 0.99, 16 *Barbastella barbastellus*. Indoors, in December: electronics, not animals. Forty of the recordings, their database rows and fifty clips are kept for the threshold work.
    *   **Clips have no budget.** Each detection wrote a clip of 1.2 to 2.7 MB, 586 MB in seven minutes. The card took 235 GB a day instead of 121, and a write 10.2 ms instead of 3.1. The Janitor frees recordings, not clips ([ADR-0040](adr/0040-storage-classes.md) §2.1), so clips at this rate end up costing recordings.
*   **Power.** The board's own rails, read from the power management chip, summed to 3.9 to 5.0 W while recording. That leaves out the fan, the USB ports and the supply's loss; nothing was measured at the wall.

Not measured: the write latency of a card after months of use, a card smaller than 128 GB, a station with one 48 kHz microphone only, and anything outdoors.

---

## Audio Inputs (Tested Devices)

The following USB Class Compliant interfaces are known to work well and have been tested in our project context.
For technical details on how these devices are configured, see [Microphone Profiles](arch/microphone_profiles.md).

### Ultrasonic (Bat Monitoring)

*   **Dodotronic Ultramic 384 EVO**
    *   *Sample Rate:* 384 kHz
    *   *Type:* Integrated USB Ultrasonic Microphone

### Audible (Birds & Ambience)

*   **RØDE NT-USB**
    *   *Sample Rate:* 48 kHz
    *   *Type:* Studio-quality Cardioid Condenser
*   **Generic Interfaces:** Most Class Compliant USB interfaces (e.g., Focusrite Scarlett, Behringer U-Phoria) work but require manual configuration.

---

## Network Requirements

*   **Connection:** Gigabit Ethernet (Strongly Preferred) or Wi-Fi (Supported).
*   **VPN / Telemetry:** The local network firewall **MUST allow outgoing UDP traffic**.
    *   This is required for **Tailscale** (uses WireGuard internally) mesh networking to establish peer-to-peer connections for fleet management.

## Power & Environment

*   **Power Supply:** Use high-quality USB-C PD supplies (Official Pi Power Supply recommended). Voltage drops can corrupt writes to the card or the SSD.
*   **Cooling:** **Active Cooling is recommended** for all deployments. The enclosure must provide sufficient airflow to prevent thermal throttling during daylight analysis processing.
