"""Configuration, ``update.env`` parsing, URL safety, and reboot-window checks (D5, R1, R6)."""

from __future__ import annotations

import datetime as dt
import ipaddress
import re
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UpdateMode = Literal["auto", "notify", "manual"]

#: Valid update modes from ``SILVASONIC_UPDATE_MODE`` (D5).
VALID_UPDATE_MODES: frozenset[str] = frozenset({"auto", "notify", "manual"})

#: Default local update window when ``SILVASONIC_UPDATE_WINDOW`` is unset (R6).
DEFAULT_UPDATE_WINDOW = "11:00-14:00"

#: Default timezone for ``SILVASONIC_UPDATE_WINDOW`` when unset (R6).
DEFAULT_UPDATE_TIMEZONE = "UTC"

#: Minimum remaining minutes inside the update window required to arm a trial (R6).
MIN_WINDOW_REMAINING_MINUTES = 20

#: Default download rate limit in KiB/s (4 MiB/s, R4).
DEFAULT_RATE_LIMIT_KIB = 4096

#: Default paths on a station.
DEFAULT_UPDATE_ENV_PATH = Path("/etc/silvasonic/update.env")
DEFAULT_STATION_ID_PATH = Path("/etc/silvasonic/station-id")

_WINDOW_RE = re.compile(r"\A(?P<sh>\d{2}):(?P<sm>\d{2})-(?P<eh>\d{2}):(?P<em>\d{2})\Z")
_CHANNEL_RE = re.compile(r"\A[a-z0-9-]{1,40}\Z")
_GROUP_RE = re.compile(r"\A[a-z0-9-]{1,40}\Z")
_PLATFORM_RE = re.compile(r"\A[a-z0-9]+(?:[-_][a-z0-9]+)+\Z")


@dataclass(frozen=True)
class UpdateConfig:
    """Validated station update configuration read from ``identity/update.env``."""

    url: str | None
    channel: str
    group: str
    mode: UpdateMode
    window_raw: str
    timezone_raw: str
    rate_limit_kib: int
    platform: str
    station_id: str | None
    url_valid: bool = True
    url_error: str | None = None


@dataclass(frozen=True)
class ParsedWindow:
    """Validated daily ``HH:MM-HH:MM`` window in a valid IANA timezone."""

    start_minutes: int
    end_minutes: int
    tz_name: str
    tz: ZoneInfo

    @property
    def crosses_midnight(self) -> bool:
        """Return True when the window wraps past 00:00 (e.g. ``22:00-02:00``)."""
        return self.end_minutes < self.start_minutes

    @property
    def duration_minutes(self) -> int:
        """Nominal window length in minutes."""
        if self.crosses_midnight:
            return (24 * 60 - self.start_minutes) + self.end_minutes
        return self.end_minutes - self.start_minutes


@dataclass(frozen=True)
class WindowEvaluation:
    """Result of checking whether ``now_utc`` falls inside the configured window."""

    in_window: bool
    invalid: bool
    remaining_minutes: float
    next_window_utc: dt.datetime | None
    detail: str


def is_loopback_host(hostname: str | None) -> bool:
    """Return True iff *hostname* is ``localhost`` or a loopback IP address."""
    if not hostname:
        return False
    low = hostname.strip().lower().rstrip(".")
    if low == "localhost":
        return True
    try:
        return ipaddress.ip_address(low).is_loopback
    except ValueError:
        return False


def validate_update_url(raw_url: str) -> tuple[str | None, str | None]:
    """Validate an update base URL: HTTPS only (HTTP only on loopback), no credentials (R1)."""
    cleaned = raw_url.strip()
    if not cleaned:
        return None, "update URL is empty"
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return None, "update URL contains whitespace or control characters"
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if parsed.username is not None or parsed.password is not None:
        return None, "update URL must not contain embedded credentials"
    if not parsed.hostname:
        return None, "update URL missing host"
    if scheme == "https":
        pass
    elif scheme == "http":
        if not is_loopback_host(parsed.hostname):
            return None, f"plain HTTP update URL refused for non-loopback host {parsed.hostname!r}"
    else:
        return None, f"unsupported update URL scheme {scheme!r} (expected https)"
    if parsed.query or parsed.fragment:
        return None, "update URL must not contain query parameters or fragments"
    return cleaned.rstrip("/"), None


def canonical_url_key(url: str) -> str:
    """Return a credential-free canonical URL string used as part of the sequence map key."""
    parsed = urllib.parse.urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    default_port = 443 if scheme == "https" else 80
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != default_port:
        netloc = f"{netloc}:{port}"
    path = parsed.path.rstrip("/")
    return f"{scheme}://{netloc}{path}"


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse simple ``KEY=VALUE`` lines from an env file, ignoring comments and blank lines."""
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    out: dict[str, str] = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            out[key] = val
    return out


def read_station_id(path: Path = DEFAULT_STATION_ID_PATH) -> str | None:
    """Read the station's canonical UUID from ``identity/station-id`` if present."""
    if not path.is_file() or path.is_symlink():
        return None
    try:
        val = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return val or None


def load_update_config(
    *,
    update_env_path: Path = DEFAULT_UPDATE_ENV_PATH,
    station_id_path: Path = DEFAULT_STATION_ID_PATH,
    platform: str = "rpi5-arm64",
) -> UpdateConfig:
    """Load ``identity/update.env`` with fail-safe ``manual`` defaults (D5)."""
    env = parse_env_file(update_env_path)

    raw_mode = env.get("SILVASONIC_UPDATE_MODE", "").strip().lower()
    mode: UpdateMode
    if raw_mode == "auto":
        mode = "auto"
    elif raw_mode == "notify":
        mode = "notify"
    else:
        # D5: missing file, missing value, or unknown value means manual.
        mode = "manual"

    raw_url = env.get("SILVASONIC_UPDATE_URL", "").strip()
    url: str | None = None
    url_valid = True
    url_error: str | None = None
    if raw_url:
        url, url_error = validate_update_url(raw_url)
        url_valid = url is not None
    else:
        url_valid = False
        url_error = "SILVASONIC_UPDATE_URL not set"

    raw_channel = env.get("SILVASONIC_UPDATE_CHANNEL", "stable").strip()
    channel = raw_channel if _CHANNEL_RE.fullmatch(raw_channel) else "stable"

    raw_group = env.get("SILVASONIC_UPDATE_GROUP", "default").strip()
    group = raw_group if _GROUP_RE.fullmatch(raw_group) else "default"

    window_raw = env.get("SILVASONIC_UPDATE_WINDOW", DEFAULT_UPDATE_WINDOW).strip()
    if "SILVASONIC_UPDATE_WINDOW" not in env:
        window_raw = DEFAULT_UPDATE_WINDOW

    tz_raw = env.get("SILVASONIC_UPDATE_TIMEZONE", DEFAULT_UPDATE_TIMEZONE).strip()
    if "SILVASONIC_UPDATE_TIMEZONE" not in env or not tz_raw:
        tz_raw = DEFAULT_UPDATE_TIMEZONE

    raw_rate = env.get("SILVASONIC_UPDATE_RATE_LIMIT_KIB", "").strip()
    rate_limit_kib = DEFAULT_RATE_LIMIT_KIB
    if raw_rate:
        try:
            parsed_rate = int(raw_rate)
            if parsed_rate >= 1:
                rate_limit_kib = parsed_rate
        except ValueError:
            rate_limit_kib = DEFAULT_RATE_LIMIT_KIB

    eff_platform = platform if _PLATFORM_RE.fullmatch(platform) else "rpi5-arm64"
    station_id = read_station_id(station_id_path)

    return UpdateConfig(
        url=url,
        channel=channel,
        group=group,
        mode=mode,
        window_raw=window_raw,
        timezone_raw=tz_raw,
        rate_limit_kib=rate_limit_kib,
        platform=eff_platform,
        station_id=station_id,
        url_valid=url_valid,
        url_error=url_error,
    )


def parse_update_window(
    window_raw: str, timezone_raw: str = DEFAULT_UPDATE_TIMEZONE
) -> tuple[ParsedWindow | None, str | None]:
    """Validate ``HH:MM-HH:MM`` and IANA timezone; returns ``(ParsedWindow, None)`` or error."""
    if not isinstance(window_raw, str):
        return None, "window is not a string"
    match = _WINDOW_RE.fullmatch(window_raw.strip())
    if match is None:
        return None, f"invalid update window format {window_raw!r} (expected HH:MM-HH:MM)"
    sh = int(match.group("sh"))
    sm = int(match.group("sm"))
    eh = int(match.group("eh"))
    em = int(match.group("em"))
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        return None, f"out-of-range time in update window {window_raw!r}"
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m == end_m:
        return None, f"zero-length update window {window_raw!r}"

    tz_name = timezone_raw.strip() if isinstance(timezone_raw, str) else ""
    if not tz_name:
        return None, "empty update timezone"
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        return None, f"invalid update timezone {tz_name!r}: {exc}"

    return ParsedWindow(start_minutes=start_m, end_minutes=end_m, tz_name=tz_name, tz=tz), None


def _window_interval_for_day(
    parsed: ParsedWindow, local_date: dt.date
) -> tuple[dt.datetime, dt.datetime]:
    """Build aware UTC ``(start, end)`` datetimes for the window starting on *local_date*."""
    sh, sm = divmod(parsed.start_minutes, 60)
    eh, em = divmod(parsed.end_minutes, 60)
    end_date = local_date + dt.timedelta(days=1) if parsed.crosses_midnight else local_date
    start_local = dt.datetime(
        local_date.year, local_date.month, local_date.day, sh, sm, tzinfo=parsed.tz
    )
    end_local = dt.datetime(end_date.year, end_date.month, end_date.day, eh, em, tzinfo=parsed.tz)
    return start_local.astimezone(dt.UTC), end_local.astimezone(dt.UTC)


def evaluate_window(
    window_raw: str,
    timezone_raw: str,
    now_utc: dt.datetime,
    *,
    min_remaining_minutes: int = MIN_WINDOW_REMAINING_MINUTES,
) -> WindowEvaluation:
    """Evaluate whether ``now_utc`` is inside the window with at least ``min_remaining_minutes``."""
    parsed, err = parse_update_window(window_raw, timezone_raw)
    if parsed is None:
        return WindowEvaluation(
            in_window=False,
            invalid=True,
            remaining_minutes=0.0,
            next_window_utc=None,
            detail=err or "invalid update window",
        )

    now = now_utc.astimezone(dt.UTC)
    now_local = now.astimezone(parsed.tz)
    today = now_local.date()

    # Check yesterday (for windows crossing midnight), today, and tomorrow/day+2.
    min_rem = dt.timedelta(minutes=min_remaining_minutes)
    next_start: dt.datetime | None = None

    for day_offset in (-1, 0, 1, 2):
        day = today + dt.timedelta(days=day_offset)
        w_start, w_end = _window_interval_for_day(parsed, day)
        if w_end <= w_start:
            continue
        if w_start <= now < w_end:
            rem = w_end - now
            rem_min = rem.total_seconds() / 60.0
            if rem >= min_rem:
                return WindowEvaluation(
                    in_window=True,
                    invalid=False,
                    remaining_minutes=rem_min,
                    next_window_utc=w_start,
                    detail=f"inside window ({rem_min:.1f} min remaining)",
                )
            # Inside window, but fewer than min_remaining_minutes left: find next window.
            continue
        if w_start > now and (w_end - w_start) >= min_rem and next_start is None:
            next_start = w_start

    # If the window itself is shorter than min_remaining_minutes, it can never satisfy R6.
    if next_start is None:
        return WindowEvaluation(
            in_window=False,
            invalid=True,
            remaining_minutes=0.0,
            next_window_utc=None,
            detail=f"update window {window_raw!r} is shorter than {min_remaining_minutes} minutes",
        )

    return WindowEvaluation(
        in_window=False,
        invalid=False,
        remaining_minutes=0.0,
        next_window_utc=next_start,
        detail="outside update window",
    )
