"""Workspace directory naming helpers shared across the Controller (ADR-0042, S8-1).

Extracted from ``container_spec.py`` so native Controller modules
(``microphone_repository``, ``recorder_config``, ``native_reconciler``) never
import container or Podman definitions.  ``container_spec.py`` re-exports these
symbols until Wave 6 removes container modules (Ruling E-5).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from silvasonic.core.database.models.system import Microphone

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _device_suffix(microphone: Microphone) -> str:
    """Derive a short, unique suffix from the microphone's hardware identity.

    Priority:
    1. Last 4 hex chars of USB serial — globally unique per device.
    2. USB bus path (dots/hyphens replaced) — unique per physical port.
       Never truncated: the ports of one hub differ only at the end (K-02).
    3. ALSA card index — fallback (unstable across reboots).

    Returns:
        Lowercase string, e.g. ``"034f"``, ``"p1d3"``, ``"p1d1d2"``, ``"c002"``.
    """
    serial = microphone.hardware.get("usb_serial", "") or ""
    if serial:
        return serial[-4:].lower()

    bus = microphone.hardware.get("usb_bus_path", "") or ""
    if bus:
        # "1-3.2" → "p1d3d2" (p=port, d=delimiter replacement)
        return "p" + bus.replace("-", "d").replace(".", "d")

    card_idx = microphone.hardware.get("alsa_card_index", 0)
    return f"c{card_idx:03d}"


def generate_workspace_name(profile_slug: str, microphone: Microphone) -> str:
    """Generate a human-readable workspace directory name.

    Combines the profile slug with a short hardware-derived suffix.
    This name is used as the Recorder workspace directory on disk
    and stored in ``microphones.workspace_name`` for the Processor Indexer
    to resolve ``microphone_id`` from filesystem paths.

    Examples::

        >>> generate_workspace_name("ultramic_384_evo", microphone_with_serial)
        'ultramic-384-evo-034f'
        >>> generate_workspace_name("rode_nt_usb", microphone_with_bus_path)
        'rode-nt-usb-p3d6'
        >>> generate_workspace_name("rode_nt_usb", microphone_on_hub_port)
        'rode-nt-usb-p1d1d2'

    Once the scan has stored a name in ``workspace_name``, that name is the
    microphone's identity and is returned as it is, whatever the current
    profile: the workspace directory and the Indexer's lookup never move.
    The slug in it is then the first profile's, which is cosmetic.  A stored
    name may be numbered (K-02) or carry the old 4-character suffix.

    Args:
        profile_slug: Microphone profile slug (e.g. ``"ultramic_384_evo"``).
        microphone: Microphone row with ``hardware`` containing its identity.

    Returns:
        Filesystem-safe, human-readable name (lowercase alphanumeric + hyphens).
    """
    stored = getattr(microphone, "workspace_name", None)
    if isinstance(stored, str) and stored:
        return stored
    safe_slug = _SLUG_RE.sub("-", profile_slug.lower()).strip("-")
    return f"{safe_slug}-{_SLUG_RE.sub('', _device_suffix(microphone).lower())}"
