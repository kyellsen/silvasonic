"""Virtual USB microphone specification, its systemd unit, and the tone check (R2).

``assets/vm_usb_mic.py`` presents a real USB Audio Class microphone (mono,
16-bit S16_LE, 384 kHz) through the kernel's ``vhci_hcd``, carrying the USB
Vendor ID, Product ID, and serial number of a known product profile
(``ultramic_384_evo``). The product's own udev rule
(``90-silvasonic-recorder.rules``), ``silvasonic-recorder udev-identify``, and
Controller ``DeviceScanner`` / ``ProfileMatcher`` enroll the microphone, write
its Recorder config, and start ``silvasonic-recorder@<instance_id>.service``.
"""

from __future__ import annotations

import dataclasses
import math
import struct
from collections.abc import Iterable, Sequence
from typing import Any

from silvasonic.test_utils.station_vm.errors import VmError

#: Identifier recorded in the ten-boot baseline JSON for the virtual USB microphone.
VIRTUAL_USB_SOUND_DRIVER: str = "vhci_hcd+uac1"

#: Kernel modules required in the Debian 13 generic kernel for the virtual USB mic.
REQUIRED_USB_MIC_MODULES: tuple[str, ...] = ("vhci_hcd", "snd_usb_audio")

#: Systemd unit of the virtual microphone; the device exists while it runs.
#: Not named ``silvasonic-*`` because product tools stop matching station units (ADR-0044, R12).
USB_MIC_UNIT: str = "vm-usb-mic.service"

#: Default known sine frequency (Hz) of the virtual microphone.
#: 4000 Hz sits cleanly above ultramic_384_evo's 1000 Hz highpass and divides
#: both 384 kHz (96 samples/cycle) and 48 kHz (12 samples/cycle) cleanly.
DEFAULT_SIGNAL_FREQ_HZ: float = 4000.0

#: Default sine amplitude (0.1 leaves 12 dB headroom for ultramic_384_evo's +12 dB gain).
DEFAULT_SIGNAL_AMPLITUDE: float = 0.1

_PROBE_FREQS_HZ: tuple[float, ...] = (
    250.0,
    440.0,
    650.0,
    1000.0,
    1500.0,
    2200.0,
    3000.0,
    4000.0,
    5500.0,
    8000.0,
)


@dataclasses.dataclass(frozen=True)
class UsbMicSpec:
    """Identity and audio geometry of the VM's virtual USB microphone."""

    profile_slug: str = "ultramic_384_evo"
    usb_vendor_id: str = "0869"
    usb_product_id: str = "0389"
    usb_serial: str = "VM000001"
    manufacturer: str = "Dodotronic"
    product: str = "UltraMic 384K"
    sample_rate_hz: int = 384000
    channels: int = 1
    sample_size_bytes: int = 2

    @property
    def instance_id(self) -> str:
        """Stable device id derived by both ``udev-identify`` and ``DeviceScanner``."""
        return f"{self.usb_vendor_id}-{self.usb_product_id}-{self.usb_serial}"

    @property
    def workspace_name(self) -> str:
        """Workspace directory name assigned by Controller ``generate_workspace_name``."""
        slug_part = self.profile_slug.lower().replace("_", "-")
        return f"{slug_part}-{self.usb_serial[-4:].lower()}"

    @property
    def recorder_unit(self) -> str:
        """Templated systemd unit started by ``90-silvasonic-recorder.rules``."""
        return f"silvasonic-recorder@{self.instance_id}.service"

    @property
    def config_path(self) -> str:
        """Controller-managed Recorder config path inside the guest."""
        return f"/var/lib/silvasonic/config/recorder/{self.instance_id}.json"


#: Default virtual USB microphone matching ``config/profiles/ultramic_384_evo.yml``.
DEFAULT_USB_MIC: UsbMicSpec = UsbMicSpec()


def check_usb_mic_modules(available_modules: Iterable[str]) -> tuple[str, ...]:
    """Verify the Debian 13 generic kernel ships every module the virtual mic needs."""
    normalized = {m.strip().replace("-", "_") for m in available_modules if m.strip()}
    missing = [mod for mod in REQUIRED_USB_MIC_MODULES if mod not in normalized]
    if missing:
        raise VmError(
            "VM kernel is missing required virtual USB microphone modules: "
            f"{', '.join(missing)}. Ensure the Debian 13 'generic' cloud image "
            "(not 'genericcloud') is used."
        )
    return REQUIRED_USB_MIC_MODULES


def render_usb_mic_service_unit(
    spec: UsbMicSpec = DEFAULT_USB_MIC,
    *,
    signal_freq_hz: float = DEFAULT_SIGNAL_FREQ_HZ,
    amplitude: float = DEFAULT_SIGNAL_AMPLITUDE,
) -> str:
    """Render the test-only systemd unit that is the virtual USB microphone.

    Ordered before the Controller, so that it stops after it: a real microphone stays powered
    until the station is off. Without the order the microphone vanished at the start of a
    shutdown, and a Controller that ran on for more than its grace period took it for unplugged
    and removed the Recorder's configuration.
    """
    return (
        "[Unit]\n"
        "Description=Silvasonic VM Virtual USB Microphone (test-only)\n"
        "After=systemd-udevd.service\n"
        "Before=silvasonic-controller.service\n"
        "\n"
        "[Service]\n"
        "Type=exec\n"
        "ExecStart=/usr/bin/python3 -I -B /usr/local/lib/silvasonic-vm/vm_usb_mic.py"
        f" --vendor-id {spec.usb_vendor_id} --product-id {spec.usb_product_id}"
        f' --manufacturer "{spec.manufacturer}" --product "{spec.product}"'
        f" --serial {spec.usb_serial} --sample-rate {spec.sample_rate_hz}"
        f" --freq-hz {signal_freq_hz:.0f} --amplitude {amplitude}\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def generate_sine_pcm_s16le(
    *,
    freq_hz: float = DEFAULT_SIGNAL_FREQ_HZ,
    sample_rate_hz: int = DEFAULT_USB_MIC.sample_rate_hz,
    duration_s: float = 0.5,
    amplitude: float = DEFAULT_SIGNAL_AMPLITUDE,
) -> bytes:
    """Generate deterministic signed 16-bit little-endian mono sine PCM bytes."""
    frames = max(1, round(sample_rate_hz * duration_s))
    scale = amplitude * 32767.0
    samples = [
        round(scale * math.sin(2.0 * math.pi * freq_hz * idx / sample_rate_hz))
        for idx in range(frames)
    ]
    return struct.pack(f"<{frames}h", *samples)


def _goertzel_power(samples: Sequence[int], sample_rate_hz: int, target_hz: float) -> float:
    n = len(samples)
    if n == 0:
        return 0.0
    omega = 2.0 * math.pi * target_hz / sample_rate_hz
    coeff = 2.0 * math.cos(omega)
    s_prev = 0.0
    s_prev2 = 0.0
    for sample in samples:
        s = sample + coeff * s_prev - s_prev2
        s_prev2 = s_prev
        s_prev = s
    power = s_prev2 * s_prev2 + s_prev * s_prev - coeff * s_prev * s_prev2
    return max(0.0, power) / (n * n)


def detect_tone_hz(
    samples: Sequence[int],
    *,
    sample_rate_hz: int = DEFAULT_USB_MIC.sample_rate_hz,
    candidate_freqs_hz: Sequence[float] = _PROBE_FREQS_HZ,
) -> float:
    """Return the dominant frequency among ``candidate_freqs_hz`` via Goertzel energy."""
    if not samples:
        raise VmError("cannot detect tone frequency from empty samples")
    best_freq = candidate_freqs_hz[0]
    best_power = -1.0
    for freq in candidate_freqs_hz:
        power = _goertzel_power(samples, sample_rate_hz, freq)
        if power > best_power:
            best_power = power
            best_freq = freq
    return best_freq


def verify_pcm_signal(
    pcm_s16le: bytes,
    *,
    sample_rate_hz: int = DEFAULT_USB_MIC.sample_rate_hz,
    expected_freq_hz: float = DEFAULT_SIGNAL_FREQ_HZ,
    min_rms: float = 500.0,
    min_snr_db: float = 12.0,
) -> dict[str, Any]:
    """Verify signed 16-bit PCM carries non-silent energy concentrated at ``expected_freq_hz``."""
    count = len(pcm_s16le) // 2
    if count < sample_rate_hz // 4:
        return {"ok": False, "error": f"too few samples: {count}", "rms": 0.0, "snr_db": 0.0}
    samples = struct.unpack(f"<{count}h", pcm_s16le[: count * 2])
    rms = math.sqrt(sum(s * s for s in samples) / count)
    target_power = _goertzel_power(samples, sample_rate_hz, expected_freq_hz)
    probes = [
        f
        for f in _PROBE_FREQS_HZ
        if abs(f - expected_freq_hz) >= 150.0 and f < sample_rate_hz / 2.0
    ]
    noise_power = max(_goertzel_power(samples, sample_rate_hz, f) for f in probes)
    snr_db = 10.0 * math.log10((target_power + 1e-12) / (noise_power + 1e-12))
    ok = rms >= min_rms and snr_db >= min_snr_db
    return {
        "ok": ok,
        "sample_rate_hz": sample_rate_hz,
        "samples_total": count,
        "duration_s": round(count / sample_rate_hz, 3),
        "rms": round(rms, 2),
        "snr_db": round(snr_db, 2),
        "expected_freq_hz": expected_freq_hz,
    }
