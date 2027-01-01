"""Read-only USB audio-class and ALSA capture card probes (ADR-0057 §2.6, mic1 D2).

Standard library only. Never opens any capture device or ALSA PCM handle; reads
only Linux sysfs (``/sys/bus/usb/devices``, ``/sys/class/sound``) and procfs
(``/proc/asound``).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

_ROOT_HUB_RE = re.compile(r"^usb\d+$")
_ROOT_HUB_IFACE_DEV_RE = re.compile(r"^\d+-0$")
_CARD_DIR_RE = re.compile(r"^card(\d+)$")
_PCM_CAPTURE_RE = re.compile(r"^pcm\d+c$")
_PROC_PCM_LINE_RE = re.compile(r"^(\d+)-\d+:")


class _UsbSysfsUnreadableError(OSError):
    """Internal signal that a sysfs USB attribute existed but could not be read."""


@dataclass(frozen=True)
class UsbAudioProbe:
    """Outcome of counting USB devices with an audio-class interface (``bInterfaceClass == 01``)."""

    readable: bool
    audio_device_count: int | None
    root_hub_count: int = 0
    reason: str = "ok"


def _read_interface_class_is_audio(iface_dir: Path) -> bool:
    cls_path = iface_dir / "bInterfaceClass"
    try:
        raw = cls_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _UsbSysfsUnreadableError(f"cannot read {cls_path}: {exc}") from exc
    if not raw:
        return False
    try:
        return int(raw, 16) == 1
    except ValueError:
        return False


def probe_usb_audio(sys_root: Path = Path("/sys")) -> UsbAudioProbe:
    """Count unique USB devices exposing at least one USB Audio Class interface (D2).

    ``readable`` is ``True`` only when ``<sys_root>/bus/usb/devices`` is
    listable, contains at least one USB root hub (``usbN``), and no existing
    interface attribute raises a read error. Unreadable sysfs is never treated
    as zero devices.
    """
    usb_dir = sys_root / "bus" / "usb" / "devices"
    try:
        entries = sorted(usb_dir.iterdir())
    except OSError as exc:
        return UsbAudioProbe(
            readable=False,
            audio_device_count=None,
            root_hub_count=0,
            reason=f"usb sysfs unreadable ({usb_dir}): {exc}",
        )

    root_hub_count = 0
    audio_devices: set[str] = set()
    try:
        for entry in entries:
            name = entry.name
            if _ROOT_HUB_RE.fullmatch(name):
                if entry.is_dir():
                    root_hub_count += 1
                continue
            if ":" in name:
                dev_key = name.split(":", 1)[0]
                if _ROOT_HUB_IFACE_DEV_RE.fullmatch(dev_key):
                    continue
                if _read_interface_class_is_audio(entry):
                    audio_devices.add(dev_key)
                continue
            if entry.is_dir():
                try:
                    children = sorted(entry.iterdir())
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise _UsbSysfsUnreadableError(f"cannot list {entry}: {exc}") from exc
                for child in children:
                    if (
                        ":" in child.name
                        and child.is_dir()
                        and _read_interface_class_is_audio(child)
                    ):
                        audio_devices.add(name)
    except _UsbSysfsUnreadableError as exc:
        return UsbAudioProbe(
            readable=False,
            audio_device_count=None,
            root_hub_count=root_hub_count,
            reason=str(exc),
        )

    if root_hub_count < 1:
        return UsbAudioProbe(
            readable=False,
            audio_device_count=None,
            root_hub_count=0,
            reason="no USB root hub listed in sysfs",
        )

    return UsbAudioProbe(
        readable=True,
        audio_device_count=len(audio_devices),
        root_hub_count=root_hub_count,
        reason="ok",
    )


def asound_absent_with_no_sound_cards(
    *,
    proc_root: Path = Path("/proc"),
    sys_root: Path = Path("/sys"),
) -> tuple[bool, str]:
    """Return ``(True, 'no_sound_cards')`` iff ``/proc/asound`` is absent with no sysfs cards.

    Matches R8/R9: holds only when ``<proc_root>/asound`` does not exist,
    ``<proc_root>`` itself is readable, and ``<sys_root>/class/sound`` has no
    ``card*`` entries (either empty directory or absent beneath a readable
    ``<sys_root>/class``).
    """
    asound_dir = proc_root / "asound"
    try:
        os.lstat(asound_dir)
    except FileNotFoundError:
        pass
    except OSError as exc:
        return False, f"cannot stat {asound_dir}: {exc}"
    else:
        return False, f"{asound_dir} exists"

    try:
        os.listdir(proc_root)
    except OSError as exc:
        return False, f"procfs unreadable ({proc_root}): {exc}"

    sys_sound = sys_root / "class" / "sound"
    try:
        os.lstat(sys_sound)
    except FileNotFoundError:
        try:
            os.listdir(sys_root / "class")
        except OSError as exc:
            return False, f"sysfs class unreadable ({sys_root / 'class'}): {exc}"
        return True, "no_sound_cards"
    except OSError as exc:
        return False, f"cannot stat {sys_sound}: {exc}"

    try:
        entries = os.listdir(sys_sound)
    except OSError as exc:
        return False, f"sysfs sound unreadable ({sys_sound}): {exc}"
    if any(name.startswith("card") for name in entries):
        return False, f"{asound_dir} missing while sound card exists in {sys_sound}"
    return True, "no_sound_cards"


def count_alsa_capture_cards(
    *,
    proc_root: Path = Path("/proc"),
    sys_root: Path = Path("/sys"),
) -> tuple[int | None, str]:
    """Count ALSA sound cards with capture capability without opening any audio device (D2)."""
    asound_root = proc_root / "asound"
    try:
        os.lstat(asound_root)
    except FileNotFoundError:
        ok_empty, reason = asound_absent_with_no_sound_cards(proc_root=proc_root, sys_root=sys_root)
        if ok_empty:
            return 0, reason
        return None, reason
    except OSError as exc:
        return None, f"cannot stat {asound_root}: {exc}"

    try:
        entries = sorted(asound_root.iterdir())
    except OSError as exc:
        return None, f"cannot list {asound_root}: {exc}"

    pcm_capture_cards: set[int] = set()
    pcm_file = asound_root / "pcm"
    if pcm_file.is_file():
        try:
            pcm_text = pcm_file.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return None, f"cannot read {pcm_file}: {exc}"
        for line in pcm_text.splitlines():
            m_pcm = _PROC_PCM_LINE_RE.match(line.strip())
            if m_pcm and "capture" in line.lower():
                pcm_capture_cards.add(int(m_pcm.group(1)))

    capture_cards: set[int] = set()
    for entry in entries:
        m = _CARD_DIR_RE.fullmatch(entry.name)
        if m is None or not entry.is_dir():
            continue
        card_idx = int(m.group(1))
        if card_idx in pcm_capture_cards:
            capture_cards.add(card_idx)
            continue
        stream0 = entry / "stream0"
        if stream0.exists():
            try:
                stream_text = stream0.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                return None, f"cannot read {stream0}: {exc}"
            _, sep, cap_part = stream_text.partition("Capture:")
            if sep and cap_part.strip():
                capture_cards.add(card_idx)
                continue
        try:
            card_children = os.listdir(entry)
        except OSError as exc:
            return None, f"cannot list {entry}: {exc}"
        if any(_PCM_CAPTURE_RE.fullmatch(child) for child in card_children):
            capture_cards.add(card_idx)

    return len(capture_cards), "ok"
