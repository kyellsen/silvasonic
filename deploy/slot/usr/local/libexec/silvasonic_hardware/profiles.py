"""Pure-stdlib parser and USB matcher for microphone profile YAML files (R2)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ProfileMatchRules:
    """USB / ALSA match criteria parsed from ``share/config/profiles/<slug>.yml``."""

    slug: str
    usb_vendor_id: str | None = None
    usb_product_id: str | None = None
    alsa_name_contains: str | None = None

    def has_criteria(self) -> bool:
        """Return True if at least one match rule is defined."""
        return bool(self.usb_vendor_id or self.usb_product_id or self.alsa_name_contains)


def _strip_yaml_comment(raw: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(raw):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return raw[:idx]
    return raw


def _unquote_yaml_scalar(raw: str) -> str | None:
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in ("null", "~"):
        return None
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
        return cleaned[1:-1]
    return cleaned


def load_profile_match_rules(profiles_dir: Path, slug: str) -> ProfileMatchRules | None:
    """Parse ``audio.match`` from ``<profiles_dir>/<slug>.yml`` without PyYAML."""
    if not slug or "/" in slug or "\\" in slug or ".." in slug:
        return None
    profile_path = profiles_dir / f"{slug}.yml"
    try:
        text = profile_path.read_text(encoding="utf-8")
    except OSError:
        return None

    in_audio = False
    audio_indent = -1
    in_match = False
    match_indent = -1
    vid: str | None = None
    pid: str | None = None
    alsa_contains: str | None = None

    for raw_line in text.splitlines():
        code = _strip_yaml_comment(raw_line).rstrip()
        if not code.strip() or code.strip() == "---":
            continue
        indent = len(code) - len(code.lstrip(" "))
        stripped = code.strip()

        if in_match and indent <= match_indent:
            in_match = False
        if in_audio and indent <= audio_indent:
            in_audio = False
            in_match = False

        if not in_audio:
            if stripped == "audio:":
                in_audio = True
                audio_indent = indent
            continue

        if not in_match:
            if stripped == "match:":
                in_match = True
                match_indent = indent
            continue

        if ":" in stripped:
            key, val_raw = stripped.split(":", 1)
            key = key.strip()
            val = _unquote_yaml_scalar(val_raw)
            if key == "usb_vendor_id" and val:
                vid = val.lower()
            elif key == "usb_product_id" and val:
                pid = val.lower()
            elif key == "alsa_name_contains" and val:
                alsa_contains = val

    return ProfileMatchRules(
        slug=slug,
        usb_vendor_id=vid,
        usb_product_id=pid,
        alsa_name_contains=alsa_contains,
    )


def load_all_profile_match_rules(profiles_dir: Path) -> list[ProfileMatchRules]:
    """Load match rules for every profile YAML in ``profiles_dir`` (M1)."""
    if not profiles_dir.is_dir():
        return []
    out: list[ProfileMatchRules] = []
    try:
        paths = sorted(profiles_dir.glob("*.yml"))
    except OSError:
        return []
    for path in paths:
        slug = path.stem
        if slug == "generic_usb":
            continue
        rules = load_profile_match_rules(profiles_dir, slug)
        if rules is not None and rules.has_criteria():
            out.append(rules)
    return out


def score_device_profile(device: dict[str, Any], rules: ProfileMatchRules) -> int:
    """Score a capture device against ``rules`` matching Controller's ``_score_profile`` (L5).

    Returns:
        ``100`` for an exact USB Vendor+Product ID match, ``50`` for an ALSA name
        substring match, or ``0`` otherwise.
    """
    usb_id = device.get("usb_id")
    dev_vid: str | None = None
    dev_pid: str | None = None
    if isinstance(usb_id, str) and ":" in usb_id:
        parts = usb_id.lower().split(":", 1)
        dev_vid, dev_pid = parts[0].strip(), parts[1].strip()

    if (
        rules.usb_vendor_id
        and rules.usb_product_id
        and dev_vid == rules.usb_vendor_id
        and dev_pid == rules.usb_product_id
    ):
        return 100

    if rules.alsa_name_contains:
        needle = rules.alsa_name_contains.lower()
        for key in ("name", "alsa_id"):
            val = device.get(key)
            if isinstance(val, str) and needle in val.lower():
                return 50

    return 0


def score_device_against_expected_profile(
    device: dict[str, Any],
    expected_rules: ProfileMatchRules,
    all_rules: Sequence[ProfileMatchRules],
) -> int:
    """Score ``device`` for ``expected_rules``, rejecting devices claimed by another profile (M1).

    Mirrors Controller's ``ProfileMatcher.match``: a name-only match (score 50)
    counts only if no other profile in ``all_rules`` claims the device with an
    exact USB Vendor+Product ID match (score 100).
    """
    expected_score = score_device_profile(device, expected_rules)
    if expected_score == 100:
        return 100
    if expected_score == 50:
        for other in all_rules:
            if other.slug != expected_rules.slug and score_device_profile(device, other) == 100:
                return 0
        return 50
    return 0


def device_matches_profile(device: dict[str, Any], rules: ProfileMatchRules) -> bool:
    """Return True if a capture audio device from inventory matches ``rules`` (R2, L5)."""
    return score_device_profile(device, rules) > 0
