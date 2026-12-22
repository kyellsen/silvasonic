"""Virtual sound card selection, udev activation rule, recorder config, and tone check (R2)."""

from __future__ import annotations

import enum
import math
import struct
from collections.abc import Iterable, Sequence
from typing import Any

from silvasonic.test_utils.station_vm.errors import VmError

#: Default known signal frequency (Hz) fed into ``snd-aloop`` playback and verified in FLAC.
DEFAULT_SIGNAL_FREQ_HZ: float = 1000.0

#: Default test instance identifier started by the VM virtual sound card udev rule.
DEFAULT_VM_INSTANCE_ID: str = "vm-loopback-0"


class SoundDriver(enum.Enum):
    """Virtual ALSA sound card driver available in the Debian 13 generic kernel."""

    ALOOP = "snd-aloop"
    DUMMY = "snd-dummy"

    @property
    def kernel_module(self) -> str:
        """Kernel module name passed to ``modprobe``."""
        return self.value

    @property
    def platform_driver(self) -> str:
        """Sysfs platform driver name under ``/sys/bus/platform/drivers/``."""
        return "snd_aloop" if self is SoundDriver.ALOOP else "snd_dummy"

    @property
    def platform_device(self) -> str:
        """Default sysfs platform device ID for hot-unplug/re-plug via ``unbind``/``bind``."""
        return "snd_aloop.0" if self is SoundDriver.ALOOP else "snd_dummy.0"

    @property
    def capture_device(self) -> str:
        """ALSA capture device string passed to ``silvasonic-recorder``."""
        return "hw:Loopback,1,0" if self is SoundDriver.ALOOP else "hw:Dummy,0,0"

    @property
    def playback_device(self) -> str | None:
        """ALSA playback device string for injecting a known tone, or ``None`` for dummy."""
        return "hw:Loopback,0,0" if self is SoundDriver.ALOOP else None

    @property
    def modprobe_args(self) -> tuple[str, ...]:
        """Module load options keeping one deterministic card and substream."""
        if self is SoundDriver.ALOOP:
            return ("snd-aloop", "pcm_substreams=1")
        return ("snd-dummy", "pcm_devs=1", "pcm_substreams=1")


def select_sound_driver(available_modules: Iterable[str]) -> SoundDriver:
    """Pick ``snd-aloop`` when shipped (supports real signal loopback), else ``snd-dummy``."""
    normalized = {m.strip().replace("_", "-") for m in available_modules if m.strip()}
    if "snd-aloop" in normalized:
        return SoundDriver.ALOOP
    if "snd-dummy" in normalized:
        return SoundDriver.DUMMY
    raise VmError(
        "VM kernel ships neither snd-aloop nor snd-dummy. "
        "Ensure the Debian 13 'generic' cloud image (not 'genericcloud') is used."
    )


def render_vm_sound_udev_rule(*, instance_id: str = DEFAULT_VM_INSTANCE_ID) -> str:
    """Render the test-only udev rule starting the unmodified Recorder unit on card add.

    Installed strictly by the VM test harness under ``/etc/udev/rules.d/`` (never
    modifying ``deploy/native/udev/90-silvasonic-recorder.rules``) because
    ``snd-aloop`` and ``snd-dummy`` are platform ALSA cards without a USB parent.
    """
    return (
        "# Test-only VM udev rule for virtual ALSA sound card (snd-aloop / snd-dummy).\n"
        'ACTION=="add|change", SUBSYSTEM=="sound", KERNEL=="card[0-9]*", '
        'ENV{SOUND_INITIALIZED}=="1", ATTR{id}=="Loopback", '
        f'TAG+="systemd", ENV{{SYSTEMD_WANTS}}+="silvasonic-recorder@{instance_id}.service"\n'
        'ACTION=="add|change", SUBSYSTEM=="sound", KERNEL=="card[0-9]*", '
        'ENV{SOUND_INITIALIZED}=="1", ATTR{id}=="Dummy", '
        f'TAG+="systemd", ENV{{SYSTEMD_WANTS}}+="silvasonic-recorder@{instance_id}.service"\n'
    )


def build_vm_recorder_config(
    *,
    instance_id: str = DEFAULT_VM_INSTANCE_ID,
    driver: SoundDriver = SoundDriver.ALOOP,
    segment_duration_s: int = 5,
    sample_rate_hz: int = 48000,
    revision: int = 1,
) -> dict[str, Any]:
    """Build a valid ``recorder-config`` v1 document targeting the VM virtual sound card."""
    return {
        "contract_version": 1,
        "revision": revision,
        "instance_id": instance_id,
        "profile_slug": "generic_usb",
        "workspace_name": instance_id,
        "device": {
            "kind": "alsa",
            "alsa_device": driver.capture_device,
        },
        "audio": {
            "sample_rate_hz": sample_rate_hz,
            "channels": 1,
            "sample_format": "S16LE",
        },
        "processing": {
            "gain_db": 0.0,
        },
        "stream": {
            "raw_enabled": True,
            "processed_enabled": False,
            "segment_duration_s": segment_duration_s,
        },
        "output_format": "flac",
        "flac_compression_level": 5,
        "heartbeat_interval_s": 5.0,
        "ring_buffer_s": 15,
        "stall_timeout_s": 10.0,
    }


def generate_sine_pcm_s16le(
    *,
    freq_hz: float = DEFAULT_SIGNAL_FREQ_HZ,
    sample_rate_hz: int = 48000,
    duration_s: float = 1.0,
    amplitude: float = 0.35,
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
    sample_rate_hz: int = 48000,
    candidate_freqs_hz: Sequence[float] = (
        250.0,
        440.0,
        650.0,
        1000.0,
        1500.0,
        2200.0,
        3500.0,
    ),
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
    sample_rate_hz: int = 48000,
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
        for f in (250.0, 440.0, 650.0, 1500.0, 2200.0, 3500.0, 6000.0)
        if abs(f - expected_freq_hz) >= 150.0
    ]
    noise_power = max(_goertzel_power(samples, sample_rate_hz, f) for f in probes)
    snr_db = 10.0 * math.log10((target_power + 1e-12) / (noise_power + 1e-12))
    ok = rms >= min_rms and snr_db >= min_snr_db
    return {
        "ok": ok,
        "samples_total": count,
        "duration_s": round(count / sample_rate_hz, 3),
        "rms": round(rms, 2),
        "snr_db": round(snr_db, 2),
        "expected_freq_hz": expected_freq_hz,
    }
