"""USB audio device scanner — detects microphones via ALSA + sysfs.

Enumerates ALSA cards from ``/proc/asound/cards``, correlates each with its
USB parent via ``sysfs``, and produces a :class:`DeviceInfo` for every
USB-audio device found.

**A read error is never "no device".**  A card list that cannot be read
raises :class:`DeviceScanError`: which microphones are connected is then
unknown, and the reconciler stops no Recorder for that cycle instead of
taking every microphone for unplugged.  A USB-Audio card whose sysfs data
cannot be read whole is unknown in this scan (:attr:`ScanResult.unknown_cards`): it is
skipped instead of getting a different stable device id (a port-bound or
``alsa-cardN`` id would make it a new microphone, and the old one look
unplugged).  An attribute that does not exist is no error: many devices have
no ``serial``.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import structlog
from pydantic import BaseModel, Field
from silvasonic.controller.recorder_config import validate_instance_id

log = structlog.get_logger()

_VALID_INSTANCE_CHAR_RE = re.compile(r"[A-Za-z0-9._-]")
_VALID_LEADING_CHAR_RE = re.compile(r"[A-Za-z0-9]")
_MAX_INSTANCE_ID_LEN = 128


def _describe_instance_id_rejection(candidate: str) -> tuple[str, str | None]:
    """Return ``(reason, offending_char)`` for a candidate failing ``INSTANCE_ID_PATTERN``."""
    if not candidate:
        return "empty_candidate", None
    if _VALID_LEADING_CHAR_RE.fullmatch(candidate[0]) is None:
        return "invalid_leading_char", candidate[0]
    for ch in candidate[1:]:
        if _VALID_INSTANCE_CHAR_RE.fullmatch(ch) is None:
            return "invalid_character", ch
    if len(candidate) > _MAX_INSTANCE_ID_LEN:
        return "exceeds_max_length", None
    return "candidate_not_in_instance_id_pattern", None


def _format_refusal_reason(
    reason: str,
    offending_char: str | None,
    *,
    has_serial: bool,
) -> str:
    """Format a human-readable refusal reason for ``device_scan`` health details."""
    target = "serial" if has_serial else "device id"
    if reason == "invalid_character" and offending_char is not None:
        return f"invalid character {offending_char!r} in {target}"
    if reason == "invalid_leading_char" and offending_char is not None:
        return f"invalid leading character {offending_char!r} in {target}"
    if reason == "exceeds_max_length":
        return f"device id exceeds {_MAX_INSTANCE_ID_LEN} characters"
    return reason


# ---------------------------------------------------------------------------
# DeviceInfo — internal model (not a DB model)
# ---------------------------------------------------------------------------

_CARDS_PATH = Path("/proc/asound/cards")
_SYS_SOUND_PATH = Path("/sys/class/sound")


def _asound_absent_with_no_sound_cards(
    cards_path: Path,
    sys_sound_path: Path | None,
) -> bool:
    """Return True only when ``/proc/asound`` is absent, ``/proc`` readable, and sysfs has no card.

    Every other condition (``/proc/asound`` exists, ``/proc`` unreadable, sysfs
    unreadable, or any ``card*`` entry present in ``/sys/class/sound``) returns
    ``False`` so the caller raises :class:`DeviceScanError`.
    """
    asound_dir = cards_path.parent
    try:
        os.lstat(asound_dir)
    except FileNotFoundError:
        pass
    except OSError:
        return False
    else:
        return False

    try:
        os.listdir(asound_dir.parent)
    except OSError:
        return False

    sys_sound = _SYS_SOUND_PATH if sys_sound_path is None else sys_sound_path
    try:
        os.lstat(sys_sound)
    except FileNotFoundError:
        try:
            os.listdir(sys_sound.parent)
        except OSError:
            return False
        return True
    except OSError:
        return False

    try:
        entries = os.listdir(sys_sound)
    except OSError:
        return False
    return not any(name.startswith("card") for name in entries)


# Regex to parse one entry from /proc/asound/cards, e.g.:
#  " 2 [UltraMic384K  ]: USB-Audio - UltraMic 384K"
_CARD_RE = re.compile(
    r"^\s*(?P<index>\d+)\s+\[(?P<id>[^\]]+)\]\s*:\s*(?P<driver>\S+)\s*-\s*(?P<name>.+)$",
)


class DeviceScanError(Exception):
    """The ALSA card list could not be read: which devices are connected is unknown."""


class CardUnreadableError(Exception):
    """A card's sysfs data could not be read whole: which device it is, is unknown."""


class DeviceInfo(BaseModel):
    """Detected hardware device info (internal, not persisted as-is)."""

    alsa_card_index: int = Field(..., description="ALSA card index")
    alsa_name: str = Field(..., description="ALSA card name (e.g. 'UltraMic 384K')")
    alsa_device: str = Field(..., description="ALSA device string (e.g. 'hw:2,0')")

    usb_vendor_id: str | None = Field(default=None, description="USB Vendor ID (hex)")
    usb_product_id: str | None = Field(default=None, description="USB Product ID (hex)")
    usb_serial: str | None = Field(default=None, description="USB serial number")
    usb_bus_path: str | None = Field(default=None, description="USB bus path (e.g. '1-3.2')")

    @property
    def stable_device_id(self) -> str:
        """Compute a stable, unique device identifier.

        Priority:
        1. ``{vendor}-{product}-{serial}`` — globally unique
        2. ``{vendor}-{product}-port{bus_path}`` — port-bound
        3. ``alsa-card{index}`` — only for an object built by hand (tests):
           :meth:`DeviceScanner.scan` never builds one without vendor and
           product id and port, it lists such a card as unknown instead.
        """
        if self.usb_vendor_id and self.usb_product_id and self.usb_serial:
            return f"{self.usb_vendor_id}-{self.usb_product_id}-{self.usb_serial}"
        if self.usb_vendor_id and self.usb_product_id and self.usb_bus_path:
            return f"{self.usb_vendor_id}-{self.usb_product_id}-port{self.usb_bus_path}"
        return f"alsa-card{self.alsa_card_index}"


class UsbInfo(BaseModel):
    """USB parent device info extracted from sysfs."""

    vendor_id: str | None = None
    product_id: str | None = None
    serial: str | None = None
    bus_path: str | None = None


# ---------------------------------------------------------------------------
# /proc/asound/cards parser
# ---------------------------------------------------------------------------


def parse_asound_cards(text: str) -> list[dict[str, str | int]]:
    """Parse ``/proc/asound/cards`` content into a list of card dicts.

    Returns:
        List of dicts with keys: ``index``, ``id``, ``driver``, ``name``.
    """
    cards: list[dict[str, str | int]] = []
    for line in text.splitlines():
        m = _CARD_RE.match(line)
        if m:
            cards.append(
                {
                    "index": int(m.group("index")),
                    "id": m.group("id").strip(),
                    "driver": m.group("driver"),
                    "name": m.group("name").strip(),
                }
            )
    return cards


# ---------------------------------------------------------------------------
# sysfs USB info extraction (pure pathlib)
# ---------------------------------------------------------------------------


def _read_sysfs(path: Path) -> str | None:
    """Read a sysfs attribute file: its stripped text, or ``None`` if absent or empty.

    Raises:
        CardUnreadableError: The file exists but cannot be read
            (permission, I/O error).
    """
    try:
        return path.read_text().strip() or None
    except FileNotFoundError:
        return None
    except OSError as e:
        raise CardUnreadableError(f"{path}: {e}") from e


def _get_usb_info_for_card(
    card_index: int,
    *,
    sys_sound_path: Path | None = None,
) -> UsbInfo:
    """Look up USB parent info for an ALSA card via sysfs.

    Resolves the ``/sys/class/sound/cardN`` (or ``<sys_sound_path>/cardN``)
    symlink and walks up the directory tree to find the USB parent device
    (``subsystem=usb``, ``DEVTYPE=usb_device``).

    Returns:
        :class:`UsbInfo` of the USB parent device.

    Raises:
        CardUnreadableError: The card is gone from sysfs, has no USB parent,
            its vendor or product id cannot be read, the device went away
            while being read, or the walk failed.  Its identity is unknown.
    """
    result = UsbInfo()

    card_path = (
        Path(f"/sys/class/sound/card{card_index}")
        if sys_sound_path is None
        else sys_sound_path / f"card{card_index}"
    )
    if not card_path.exists():
        msg = f"card{card_index}: not in sysfs"
        raise CardUnreadableError(msg)

    try:
        # Resolve symlink to real sysfs device path
        real_path = card_path.resolve()

        # Walk up the directory tree to find the USB parent device
        current = real_path
        while current != current.parent:
            subsystem_link = current / "subsystem"
            if subsystem_link.is_symlink():
                subsystem_name = Path(os.readlink(subsystem_link)).name
                if subsystem_name == "usb":
                    # Check devtype via uevent file
                    uevent = _read_sysfs(current / "uevent")
                    if uevent and "DEVTYPE=usb_device" in uevent:
                        result.vendor_id = _read_sysfs(current / "idVendor")
                        result.product_id = _read_sysfs(current / "idProduct")
                        result.serial = _read_sysfs(current / "serial")
                        result.bus_path = current.name  # e.g. "1-3.2"
                        # Every USB device has both ids; one missing, or the
                        # device gone now, means it went away while being
                        # read, and a missing serial may be part of that.
                        # The card's own directory goes first when it is
                        # unplugged (sysfs removes children before parents):
                        # once it is gone, the walk may have climbed past
                        # the vanished device to its hub.
                        if (
                            not (result.vendor_id and result.product_id)
                            or not current.exists()
                            or not real_path.exists()
                        ):
                            msg = f"card{card_index}: USB device went away while being read"
                            raise CardUnreadableError(msg)
                        # A sound card is never a root hub's own function
                        if current.name.startswith("usb"):
                            msg = f"card{card_index}: walk reached the root hub {current.name}"
                            raise CardUnreadableError(msg)
                        return result
            current = current.parent
    except CardUnreadableError:
        raise
    except Exception as e:
        # Debug: the reconciler logs the reason once, when the card turns unknown
        log.debug("device_scanner.usb_lookup_failed", card_index=card_index, exc_info=True)
        raise CardUnreadableError(f"card{card_index}: {type(e).__name__}: {e}") from e

    msg = f"card{card_index}: no USB parent device in sysfs"
    raise CardUnreadableError(msg)


# ---------------------------------------------------------------------------
# DeviceScanner
# ---------------------------------------------------------------------------


@dataclass
class ScanResult:
    """One scan: the devices identified, the unreadable cards, and refused serials."""

    devices: list[DeviceInfo] = field(default_factory=list)
    #: ALSA indexes of USB-Audio cards whose identity could not be read.
    unknown_cards: list[int] = field(default_factory=list)
    #: Why each of ``unknown_cards`` could not be read, by ALSA index.
    errors: dict[int, str] = field(default_factory=dict)
    #: ALSA indexes of USB-Audio cards refused because their derived id fails INSTANCE_ID_PATTERN.
    refused_cards: list[int] = field(default_factory=list)
    #: Human-readable reason each of ``refused_cards`` was refused, by ALSA index.
    refused_reasons: dict[int, str] = field(default_factory=dict)
    #: Derived candidate ``hardware_id`` of each refused card, by ALSA index (so
    #: an existing DB row for a plugged-in refused card is not marked disconnected).
    refused_device_ids: dict[int, str] = field(default_factory=dict)


class DeviceScanner:
    """Scan for USB audio devices by reading ALSA cards and correlating with sysfs."""

    def __init__(
        self,
        cards_path: Path = _CARDS_PATH,
        *,
        sys_sound_path: Path | None = None,
    ) -> None:
        """Initialize with paths to the ALSA cards file and optional sysfs sound class."""
        self._cards_path = cards_path
        self._sys_sound_path = sys_sound_path
        # Card index -> refused candidate string last logged (logged once per card + state change).
        self._refused_cards: dict[int, str] = {}

    def scan(self) -> ScanResult:
        """Enumerate the USB-Audio devices connected now.

        Reads ``/proc/asound/cards``, filters for USB-Audio drivers, and
        enriches each card with USB info from sysfs.  A card whose sysfs data
        cannot be read whole is listed in ``unknown_cards`` instead.  A card
        whose derived identity fails ``INSTANCE_ID_PATTERN`` is refused (omitted
        from both ``devices`` and ``unknown_cards``, listed in ``refused_cards``,
        and logged once per card and state change).

        Raises:
            DeviceScanError: The card list cannot be read (missing, permission,
                I/O error).
        """
        try:
            text = self._cards_path.read_text()
        except FileNotFoundError as e:
            if _asound_absent_with_no_sound_cards(self._cards_path, self._sys_sound_path):
                for cleared_index in sorted(self._refused_cards.keys()):
                    log.info("device_scanner.refused_card_cleared", card_index=cleared_index)
                self._refused_cards = {}
                log.debug("device_scanner.no_sound_cards", path=str(self._cards_path))
                return ScanResult()
            # The reconciler logs a change of this state, not every scan
            log.debug("device_scanner.cards_unreadable", path=str(self._cards_path), error=str(e))
            raise DeviceScanError(f"{self._cards_path}: {e}") from e
        except OSError as e:
            # The reconciler logs a change of this state, not every scan
            log.debug("device_scanner.cards_unreadable", path=str(self._cards_path), error=str(e))
            raise DeviceScanError(f"{self._cards_path}: {e}") from e

        cards = parse_asound_cards(text)
        result = ScanResult()
        current_refused: dict[int, str] = {}

        for card in cards:
            driver = str(card["driver"])
            if driver != "USB-Audio":
                continue

            index = int(card["index"])
            try:
                usb = (
                    _get_usb_info_for_card(index)
                    if self._sys_sound_path is None
                    else _get_usb_info_for_card(index, sys_sound_path=self._sys_sound_path)
                )
            except CardUnreadableError as e:
                # Debug: the reconciler logs a change of the unknown cards
                log.debug("device_scanner.card_unknown", card_index=index, error=str(e))
                result.unknown_cards.append(index)
                result.errors[index] = str(e)[:200]
                continue

            info = DeviceInfo(
                alsa_card_index=index,
                alsa_name=str(card["name"]),
                alsa_device=f"hw:{index},0",
                usb_vendor_id=usb.vendor_id,
                usb_product_id=usb.product_id,
                usb_serial=usb.serial,
                usb_bus_path=usb.bus_path,
            )
            candidate = info.stable_device_id
            try:
                validate_instance_id(candidate)
            except ValueError:
                reason, offending_char = _describe_instance_id_rejection(candidate)
                result.refused_cards.append(index)
                result.refused_reasons[index] = _format_refusal_reason(
                    reason, offending_char, has_serial=bool(usb.serial)
                )
                result.refused_device_ids[index] = candidate
                current_refused[index] = candidate
                if self._refused_cards.get(index) != candidate:
                    log_fields: dict[str, object] = {
                        "card_index": index,
                        "candidate": candidate,
                        "reason": reason,
                        "usb_vendor_id": usb.vendor_id,
                        "usb_product_id": usb.product_id,
                        "usb_bus_path": usb.bus_path,
                    }
                    if offending_char is not None:
                        log_fields["offending_char"] = offending_char
                    log.warning("device_scanner.serial_refused", **log_fields)
                continue

            result.devices.append(info)

        for cleared_index in sorted(self._refused_cards.keys() - current_refused.keys()):
            log.info("device_scanner.refused_card_cleared", card_index=cleared_index)
        self._refused_cards = current_refused

        log.debug(
            "device_scanner.scan_complete",
            devices_found=len(result.devices),
            unknown_cards=result.unknown_cards,
            refused_cards=result.refused_cards,
        )
        return result

    def scan_all(self) -> list[DeviceInfo]:
        """The devices :meth:`scan` identifies; cards it could not identify are left out.

        Raises:
            DeviceScanError: The card list cannot be read.
        """
        return self.scan().devices
