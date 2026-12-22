"""Virtual USB UAC2 microphone specification, systemd units, and tone check (R2).

Uses Debian 13's ``dummy_hcd`` + configfs ``usb_f_uac2`` gadget to present a
real USB Audio Class 2 microphone (mono, 16-bit S16_LE, 384 kHz) carrying the
USB Vendor ID, Product ID, and serial number of a known product profile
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

#: Identifier recorded in the ten-boot baseline JSON for the virtual USB UAC2 mic.
VIRTUAL_USB_SOUND_DRIVER: str = "dummy_hcd+uac2"

#: Kernel modules required in the Debian 13 generic kernel for the virtual USB mic.
REQUIRED_USB_GADGET_MODULES: tuple[str, ...] = (
    "dummy_hcd",
    "libcomposite",
    "snd_usb_audio",
)

#: Default known sine frequency (Hz) fed into the UAC2 gadget playback side.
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
    """Identity and audio geometry of the VM's virtual USB UAC2 microphone."""

    profile_slug: str = "ultramic_384_evo"
    usb_vendor_id: str = "0869"
    usb_product_id: str = "0389"
    usb_serial: str = "VM000001"
    manufacturer: str = "Dodotronic"
    product: str = "UltraMic 384K"
    sample_rate_hz: int = 384000
    channels: int = 1
    sample_size_bytes: int = 2
    gadget_name: str = "silvasonic-vm-mic"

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

    @property
    def udc_attr_path(self) -> str:
        """Configfs UDC attribute written in place to unplug or re-plug the USB gadget."""
        return f"/sys/kernel/config/usb_gadget/{self.gadget_name}/UDC"

    @property
    def channel_mask(self) -> int:
        """Bitmask for ``usb_f_uac2`` ``p_chmask`` (``1`` = mono)."""
        return (1 << self.channels) - 1


#: Default virtual USB microphone matching ``config/profiles/ultramic_384_evo.yml``.
DEFAULT_USB_MIC: UsbMicSpec = UsbMicSpec()


def check_usb_gadget_modules(available_modules: Iterable[str]) -> tuple[str, ...]:
    """Verify the Debian 13 generic kernel ships every required USB UAC2 gadget module."""
    normalized = {m.strip().replace("-", "_") for m in available_modules if m.strip()}
    missing = [mod for mod in REQUIRED_USB_GADGET_MODULES if mod not in normalized]
    if missing:
        raise VmError(
            "VM kernel is missing required virtual USB microphone modules: "
            f"{', '.join(missing)}. Ensure the Debian 13 'generic' cloud image "
            "(not 'genericcloud') is used."
        )
    return REQUIRED_USB_GADGET_MODULES


def render_uac2_gadget_service_unit(spec: UsbMicSpec = DEFAULT_USB_MIC) -> str:
    """Render the test-only systemd unit that attaches the virtual USB UAC2 mic at boot."""
    return (
        "[Unit]\n"
        "Description=Silvasonic VM Virtual USB UAC2 Microphone (test-only)\n"
        "Before=sound.target silvasonic-controller.service\n"
        "After=systemd-udevd.service\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=yes\n"
        f"Environment=SILVASONIC_VM_GADGET_NAME={spec.gadget_name}\n"
        f"Environment=SILVASONIC_VM_USB_VID={spec.usb_vendor_id}\n"
        f"Environment=SILVASONIC_VM_USB_PID={spec.usb_product_id}\n"
        f"Environment=SILVASONIC_VM_USB_SERIAL={spec.usb_serial}\n"
        f'Environment="SILVASONIC_VM_USB_MANUFACTURER={spec.manufacturer}"\n'
        f'Environment="SILVASONIC_VM_USB_PRODUCT={spec.product}"\n'
        f"Environment=SILVASONIC_VM_SAMPLE_RATE={spec.sample_rate_hz}\n"
        f"Environment=SILVASONIC_VM_CHMASK={spec.channel_mask}\n"
        f"Environment=SILVASONIC_VM_SSIZE={spec.sample_size_bytes}\n"
        "ExecStart=/usr/local/lib/silvasonic-vm/vm_uac2_gadget.sh up\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def render_signal_feeder_service_unit(
    spec: UsbMicSpec = DEFAULT_USB_MIC,
    *,
    signal_freq_hz: float = DEFAULT_SIGNAL_FREQ_HZ,
    amplitude: float = DEFAULT_SIGNAL_AMPLITUDE,
) -> str:
    """Render the test-only systemd unit feeding a known sine tone into the UAC2 gadget."""
    return (
        "[Unit]\n"
        "Description=Silvasonic VM Virtual USB Mic Signal Feeder (test-only)\n"
        "After=silvasonic-vm-usbgadget.service sound.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        "ExecStart=/usr/bin/python3 -I -B /usr/local/lib/silvasonic-vm/vm_signal_feeder.py"
        f" --device auto --sample-rate {spec.sample_rate_hz}"
        f" --freq-hz {signal_freq_hz} --amplitude {amplitude}\n"
        "Restart=always\n"
        "RestartSec=1\n"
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
