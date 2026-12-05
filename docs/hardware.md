# Hardware Specifications

> **Status:** Implemented · **Tier:** Hardware

This document defines the recommended hardware platforms and peripherals for the Silvasonic recording station.

## Compute & Storage Classifications

### Recommended Specification (Production Target)

The standard deployment target for optimal performance and reliability.

*   **SBC:** Raspberry Pi 5
*   **RAM:** 8 GB
*   **Storage:** 256 GB M.2 NVMe SSD (Gen 2/3) via PCIe HAT
*   **Cooling:** Active Cooler (Mandatory)
*   **Power:** Official 27W USB-C Power Supply

### Minimum Specification

Capable of running the core recording stack, though some analysis features may require tuning.

*   **SBC:** Raspberry Pi 5
*   **RAM:** 4 GB
    *   *Note:* Running concurrent heavy inference models (e.g., BirdNET + BatDetect) may be memory-constrained.
*   **Storage:** 128 GB M.2 NVMe SSD
*   **Constraint:** **NVMe is mandatory.** SD Cards are strictly prohibited for production data storage due to low write endurance and throughput limits. See [ADR-0015](adr/0015-nvme-only-storage.md).

### Experimental / Legacy

Hardware that is technically capable but **not officially tested or supported** for long-term production usage.

*   **SBC:** Raspberry Pi 4 Model B (4GB/8GB)
*   **Storage:** External SSD via USB 3.0
    *   *Warning:* USB-attached storage is less reliable than PCIe NVMe and may suffer from bus contention.
    *   *Constraint:* USB Boot is supported for legacy Pi 4, but **SD Cards remain prohibited** (see [ADR-0015](adr/0015-nvme-only-storage.md)).

---

## Storage Policy: "NVMe Only"

Silvasonic follows a strict storage policy to maximize data integrity and write endurance. See [ADR-0015](adr/0015-nvme-only-storage.md) for the full rationale.

1.  **Provisioning (over USB):** The operating system is written to the NVMe over USB with `rpiboot`. No SD card is involved (decided on 2026-12-05, [Milestone v0.14.0](development/milestones/milestone_0_14_0.md)).
2.  **Production (No SD Card):** The system boots and runs entirely from the NVMe SSD. A card left in the slot **MUST be removed**.

Whether a 48 kHz station may run from an endurance SD card without an NVMe is open; ADR-0040 decides it from a measurement ([Milestone v0.9.0](development/milestones/milestone_0_9_0.md)).

---

## Measurement Device

> **Status:** AS-IS — installed over USB, read and first measured on 2026-12-05, on the USB-C supply. Two five-minute runs; nothing on PoE, nothing with the case closed for hours.

The one device the hardware measurements of v0.8.1, v0.9.0, v0.13.0 and v0.14.0 run on. It runs stock Raspberry Pi OS Lite (Debian 13, kernel 6.18) from the NVMe until the station image of v0.14.0 exists.

| Part | Model | Read on 2026-12-05 | Still open |
| --- | --- | --- | --- |
| Board | Raspberry Pi 5, 8 GB, revision 1.1 (`d04171`) | Boots from the NVMe with the factory boot order (`BOOT_ORDER=0xf461`: SD card, then NVMe) and an empty card slot. Bootloader release of 2026-09-25. | Bootloader update to the release of 2026-12-02 |
| HAT | GeeekPi P33, M.2 NVMe (M-key, 2230 to 2280) with PoE+ (802.3at, up to 25.5 W at the switch) | The PCIe link comes up without an entry in `config.txt`. The HAT has no ID EEPROM (no `hat` node in the device tree). | Everything on PoE: the 5 V the HAT delivers under load, and whether the USB ports get their full current (`usb_max_current_enable`) |
| SSD | Samsung SSD 990, 1 TB (MZ-V9V1T0BW), firmware `0B2QLXL7` | One lane at 5 GT/s (Gen 2); 463 MB/s sequential read; 37 °C idle. The controller reports as Samsung BM9C1 (PCI `144d:a80f`), which the PCI ID list names a DRAM-less QLC drive; it uses a 32 MiB host memory buffer. | Rated write endurance against a station's write volume; temperature and power draw while recording. Gen 3 is not planned: Gen 2 is many times what a station writes. |
| Cooling | Raspberry Pi Active Cooler, under the HAT, in GeeekPi's aluminium case | Fan on the board's header: off at 44 °C idle, 2300 rpm at the lowest step, 6900 rpm at full. | Temperature under analysis load with the case closed |
| Power | Raspberry Pi 27 W USB-C Power Supply for the bench; PoE+ in the field | On the USB-C supply: 5 A negotiated, 5.13 V at the board, `get_throttled` `0x0`, full USB current enabled. | The same with microphones attached, under load, and on PoE |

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

The load after the start lasted about 25 minutes and ended by itself while the Controller kept reconciling once a second. It came back after each later start and once 70 minutes into a run. Its cause is not found.

Limited to 2 GB of RAM (`mem=2G` on the kernel command line), the same stack ran for five minutes beside a process holding 240 MiB, the size third parties report for one checkpoint of the bat model: 720 MiB stayed available, 76 MiB went to compressed swap, the kernel killed nothing, and all 29 segments of each stream were written. A run of hours, the real bat model and BirdNET+ V3.0 are not measured.

The device takes its installation over USB from a laptop's USB-C port with HAT, SSD and fan attached. One of two attempts stopped while the Pi loaded its boot files and went through after reconnecting.

The bench runs on the USB-C supply or on PoE, never on both at once.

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

*   **Power Supply:** Use high-quality USB-C PD supplies (Official Pi Power Supply recommended). Voltage drops can cause NVMe instability.
*   **Cooling:** **Active Cooling is recommended** for all deployments. The enclosure must provide sufficient airflow to prevent thermal throttling during daylight analysis processing.
