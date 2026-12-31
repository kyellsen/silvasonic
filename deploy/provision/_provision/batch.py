"""TOML batch file parser and full §2.3 validator with line numbers (ADR-0057 §2.3, §2.8, §2.9).

Collects every validation error of a batch file in a single pass, each with its
source line number, refusing unknown keys and anything that looks like a secret.
"""

from __future__ import annotations

import base64
import math
import re
import tomllib
import unicodedata
import urllib.parse
from collections.abc import Mapping, Set
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from zoneinfo import available_timezones

from _provision import load_abp4_install_module
from _provision.secrets import BCRYPT_INLINE_RE, SECRET_REF_RE, WPA_HEX_PSK_RE, SecretRedactor

#: Default update mirror URL from ADR-0044 §2.4 and ADR-0057 §2.8.
DEFAULT_UPDATE_URL: str = "https://updates.silvasonic.de"

#: Supported station language until station settings store a language (ADR-0057 §2.3).
SUPPORTED_LANGUAGES: frozenset[str] = frozenset({"en"})

#: Allowed update channels (ADR-0057 §2.3, §2.8).
VALID_UPDATE_CHANNELS: frozenset[str] = frozenset({"stable", "beta"})

#: Allowed update modes (ADR-0044 §6, up2 D5, R11).
VALID_UPDATE_MODES: frozenset[str] = frozenset({"auto", "notify", "manual"})

#: Default local update window when omitted (up2 R6, R11).
DEFAULT_UPDATE_WINDOW: str = "11:00-14:00"

_UPDATE_WINDOW_RE: re.Pattern[str] = re.compile(
    r"^(?P<sh>\d{2}):(?P<sm>\d{2})-(?P<eh>\d{2}):(?P<em>\d{2})$"
)

#: Allowed identifier format for ``batch.id`` and ``batch.group`` (ADR-0057 §2.3).
_SLUG_ID_RE: re.Pattern[str] = re.compile(r"^[a-z0-9-]{1,40}$")

#: Lowercase SHA-256 hex digest.
_SHA256_RE: re.Pattern[str] = re.compile(r"^[0-9a-f]{64}$")

#: Hostname pattern matching ``scripts/build_image.py:431`` (at most 63 chars).
_HOSTNAME_RE: re.Pattern[str] = re.compile(r"^[a-zA-Z0-9]([a-zA-Z0-9.-]{0,61}[a-zA-Z0-9])?$")

#: Wi-Fi ISO 3166-1 alpha-2 country code matching ``scripts/build_image.py:432``.
_WIFI_COUNTRY_RE: re.Pattern[str] = re.compile(r"^[A-Z]{2}$")

#: Secret-like key names refused anywhere in the batch file.
_SECRET_KEY_RE: re.Pattern[str] = re.compile(
    r"(?:^|_)(?:password|passwd|pass|passphrase|password_hash|psk|secret|token|"
    r"api_key|private_key|encryption_key|credential|credentials|bearer|htpasswd|"
    r"wifi_key|wifi_psk|wifi_password|fleet_token|station_token|gateway_password|"
    r"gateway_hash|ssh_private_key)(?:$|_)",
    re.IGNORECASE,
)

#: Inline secret value patterns refused in batch files (never echoed in errors).
_FLEET_TOKEN_RE: re.Pattern[str] = re.compile(r"\bsft_[A-Za-z0-9._-]{6,}")
_PEM_PRIVATE_KEY_HEADER_RE: re.Pattern[str] = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----",
    re.IGNORECASE,
)
_INLINE_SSH_PUBKEY_RE: re.Pattern[str] = re.compile(
    r"^(?:ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)|sk-ssh-ed25519@openssh\.com|"
    r"sk-ecdsa-sha2-nistp256@openssh\.com)\s+"
)

#: Recognized OpenSSH public key algorithms for files listed in ``ssh_keys``.
_OPENSSH_PUBKEY_TYPES: frozenset[str] = frozenset(
    {
        "ssh-ed25519",
        "ssh-rsa",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
        "sk-ssh-ed25519@openssh.com",
        "sk-ecdsa-sha2-nistp256@openssh.com",
    }
)

#: Non-secret allowlisted operator keys for optional ``station_env`` (ADR-0056 §2.6, ADR-0057 §2.5).
ALLOWED_STATION_ENV_KEYS: frozenset[str] = frozenset(
    {
        "SILVASONIC_API_WRITES_ENABLED",
        "SILVASONIC_ARCHIVE_BUDGET_BYTES",
        "SILVASONIC_ARCHIVE_BUDGET_START",
        "SILVASONIC_ARCHIVE_BUDGET_END",
    }
)

_TOP_LEVEL_KEYS: frozenset[str] = frozenset({"batch", "defaults", "stations"})

_BATCH_KEYS: frozenset[str] = frozenset(
    {
        "id",
        "bundle",
        "bundle_sha256",
        "fleet_url",
        "group",
        "update_channel",
        "update_url",
        "update_mode",
        "update_window",
    }
)

_DEFAULTS_KEYS: frozenset[str] = frozenset(
    {
        "latitude",
        "longitude",
        "timezone",
        "language",
        "microphone_profile",
        "microphones_expected",
        "wifi",
        "wifi_country",
        "gateway_login",
        "ssh_keys",
        "network_helper",
        "station_env",
        "hardware",
        "update_mode",
        "update_window",
    }
)

_HARDWARE_KEYS: frozenset[str] = frozenset({"ram_gib_min", "fan", "medium", "network", "power"})
_VALID_HARDWARE_MEDIA: frozenset[str] = frozenset({"sd", "nvme", "any"})
_VALID_HARDWARE_NETWORKS: frozenset[str] = frozenset({"ethernet", "wifi"})
_VALID_HARDWARE_POWERS: frozenset[str] = frozenset({"supply", "poe"})

_STATION_KEYS: frozenset[str] = _DEFAULTS_KEYS | frozenset({"name", "host"})

_VALID_TIMEZONES: frozenset[str] = frozenset(available_timezones())


_INLINE_REDACTOR = SecretRedactor()


@dataclass(frozen=True)
class ValidationIssue:
    """One validation finding in a batch file with its source line number."""

    line: int
    field: str
    code: str
    message: str

    def __post_init__(self) -> None:
        """Scrub any inline secret pattern from ``message`` for CLI and library callers (F13)."""
        scrubbed = _INLINE_REDACTOR.redact(self.message)
        if scrubbed != self.message:
            object.__setattr__(self, "message", scrubbed)

    def format_line(self, batch_path: Path) -> str:
        """Render a single-line diagnostic ``<path>:<line>: [<code] <field>: <message>``."""
        return f"{batch_path}:{self.line}: [{self.code}] {self.field}: {self.message}"

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "line": self.line,
            "field": self.field,
            "code": self.code,
            "message": self.message,
        }


@dataclass(frozen=True)
class HardwareExpectation:
    """Validated per-station hardware bench expectations (ADR-0057 §2.6, hw1 R4)."""

    ram_gib_min: int = 4
    fan: bool = True
    medium: Literal["sd", "nvme", "any"] = "any"
    network: tuple[str, ...] = ("ethernet",)
    power: Literal["supply", "poe"] = "supply"


@dataclass(frozen=True)
class StationSpec:
    """Validated specification of one station from a batch file."""

    index: int
    line: int
    name: str
    host: str
    latitude: float | None
    longitude: float | None
    timezone: str | None
    language: str
    microphone_profile: str | None
    microphones_expected: int
    wifi: str | None
    wifi_country: str | None
    gateway_login: str
    ssh_keys: tuple[Path, ...]
    network_helper: bool
    station_env: tuple[tuple[str, str], ...]
    hardware: HardwareExpectation = HardwareExpectation()
    update_mode: Literal["auto", "notify", "manual"] | None = None
    update_window: str | None = None


@dataclass(frozen=True)
class BatchSpec:
    """Validated batch file model."""

    source_path: Path
    batch_id: str
    bundle_path: Path
    bundle_sha256: str | None
    fleet_url: str | None
    group: str
    update_channel: str
    update_url: str
    stations: tuple[StationSpec, ...]
    update_mode: Literal["auto", "notify", "manual"] = "manual"
    update_window: str = DEFAULT_UPDATE_WINDOW


def _strip_toml_comment(line: str) -> str:
    """Remove trailing TOML comment outside single/double quotes."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#":
                return line[:idx]
    return line


def _bracket_delta_outside_strings(line: str) -> int:
    """Count ``[`` minus ``]`` in *line*, ignoring brackets inside TOML quoted strings."""
    in_single = False
    in_double = False
    escaped = False
    delta = 0
    for ch in line:
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "[":
                delta += 1
            elif ch == "]":
                delta -= 1
    return delta


def _count_array_items_on_line(code: str) -> int:
    """Count string-literal array elements on one line of a multi-line TOML array."""
    in_single = False
    in_double = False
    escaped = False
    count = 0
    for ch in code:
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
                count += 1
        elif in_single:
            if ch == "'":
                in_single = False
                count += 1
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
    return count


def _scan_toml_lines(text: str) -> dict[str, int]:
    """Map dotted field paths (including ``stations[i].<key>`` and array items) to line numbers."""
    line_map: dict[str, int] = {}
    current_prefix = ""
    station_index = -1
    in_multiline: str | None = None
    bracket_depth = 0
    active_array_key: str | None = None
    active_array_idx = 0

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        if in_multiline is not None:
            if in_multiline in raw_line:
                in_multiline = None
            continue

        code = _strip_toml_comment(raw_line).strip()
        if not code:
            continue

        if bracket_depth > 0:
            if active_array_key is not None:
                n_items = _count_array_items_on_line(code)
                for _ in range(n_items):
                    line_map.setdefault(f"{active_array_key}[{active_array_idx}]", line_no)
                    active_array_idx += 1
            bracket_depth += _bracket_delta_outside_strings(code)
            if bracket_depth <= 0:
                bracket_depth = 0
                active_array_key = None
                active_array_idx = 0
            continue

        if code.startswith("[[") and code.endswith("]]"):
            table_name = code[2:-2].strip()
            if table_name == "stations":
                station_index += 1
                current_prefix = f"stations[{station_index}]"
                line_map.setdefault("stations", line_no)
                line_map[current_prefix] = line_no
            else:
                current_prefix = table_name
                line_map.setdefault(table_name, line_no)
            continue

        if code.startswith("[") and code.endswith("]"):
            table_name = code[1:-1].strip()
            if table_name.startswith("stations.") and station_index >= 0:
                sub = table_name.removeprefix("stations.")
                current_prefix = f"stations[{station_index}].{sub}"
            else:
                current_prefix = table_name
            line_map.setdefault(current_prefix, line_no)
            continue

        if "=" in code:
            lhs, rhs = code.split("=", 1)
            raw_key = lhs.strip().strip('"').strip("'")
            full_key = f"{current_prefix}.{raw_key}" if current_prefix else raw_key
            line_map.setdefault(full_key, line_no)
            rhs_s = rhs.strip()
            if rhs_s.startswith('"""') and rhs_s.count('"""') == 1:
                in_multiline = '"""'
            elif rhs_s.startswith("'''") and rhs_s.count("'''") == 1:
                in_multiline = "'''"
            else:
                delta = _bracket_delta_outside_strings(rhs_s)
                if delta > 0:
                    bracket_depth = delta
                    active_array_key = full_key
                    n_items = _count_array_items_on_line(rhs_s)
                    for item_idx in range(n_items):
                        line_map.setdefault(f"{active_array_key}[{item_idx}]", line_no)
                    active_array_idx = n_items

    return line_map


def _is_secret_key(key: str) -> bool:
    return bool(_SECRET_KEY_RE.search(key))


def _value_looks_like_secret(value: Any) -> bool:
    if isinstance(value, str):
        return bool(
            BCRYPT_INLINE_RE.search(value)
            or _FLEET_TOKEN_RE.search(value)
            or _PEM_PRIVATE_KEY_HEADER_RE.search(value)
        )
    if isinstance(value, list):
        return any(_value_looks_like_secret(item) for item in value)
    if isinstance(value, dict):
        return any(_is_secret_key(str(k)) or _value_looks_like_secret(v) for k, v in value.items())
    return False


def _has_control_or_format_chars(text: str) -> bool:
    return any(unicodedata.category(ch) in {"Cc", "Cf"} for ch in text)


def derive_host_from_name(name: str) -> str | None:
    """Derive default hostname ``silvasonic-<ascii-slug>`` (at most 63 chars) from *name*."""
    folded = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", folded).strip("-")
    if not slug:
        return None
    candidate = f"silvasonic-{slug}"[:63].rstrip("-.")
    if not candidate or not _HOSTNAME_RE.fullmatch(candidate):
        return None
    return candidate


def _validate_https_url(
    raw: Any,
    *,
    field: str,
    line: int,
    issues: list[ValidationIssue],
) -> str | None:
    if not isinstance(raw, str):
        issues.append(
            ValidationIssue(line, field, "invalid_type", "must be an https:// URL string")
        )
        return None
    cleaned = raw.strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        issues.append(
            ValidationIssue(
                line,
                field,
                "invalid_value",
                "URL must not be empty or contain whitespace/control characters",
            )
        )
        return None
    parts = urllib.parse.urlsplit(cleaned)
    if parts.username is not None or parts.password is not None:
        issues.append(
            ValidationIssue(
                line,
                field,
                "secret_in_batch",
                "URL must not embed credentials",
            )
        )
        return None
    if _value_looks_like_secret(cleaned):
        issues.append(
            ValidationIssue(
                line,
                field,
                "secret_in_batch",
                "URL must not contain secret tokens or credentials",
            )
        )
        return None
    install_mod = load_abp4_install_module()
    try:
        validated: str = install_mod._validate_fleet_url(cleaned, allow_http=False)
    except install_mod.InstallerError:
        issues.append(ValidationIssue(line, field, "invalid_value", "must be a valid https:// URL"))
        return None
    return validated


def _validate_secret_ref_field(
    raw: Any,
    *,
    field: str,
    line: int,
    issues: list[ValidationIssue],
) -> str | None:
    if not isinstance(raw, str) or not raw:
        issues.append(
            ValidationIssue(line, field, "invalid_type", "must be a non-empty secret reference")
        )
        return None
    if (
        _value_looks_like_secret(raw)
        or WPA_HEX_PSK_RE.fullmatch(raw)
        or ":" in raw
        or "=" in raw
        or "$" in raw
        or any(ch.isspace() for ch in raw)
    ):
        issues.append(
            ValidationIssue(
                line,
                field,
                "secret_in_batch",
                "looks like an inline secret rather than a secret reference name",
            )
        )
        return None
    if not SECRET_REF_RE.fullmatch(raw):
        issues.append(
            ValidationIssue(
                line,
                field,
                "invalid_value",
                "secret reference must match [A-Za-z0-9][A-Za-z0-9._/-]{0,127}",
            )
        )
        return None
    return raw


def _validate_ssh_key_file(
    raw_entry: Any,
    *,
    base_dir: Path,
    field: str,
    line: int,
    issues: list[ValidationIssue],
    require_exists: bool = True,
) -> Path | None:
    if not isinstance(raw_entry, str) or not raw_entry.strip():
        issues.append(
            ValidationIssue(line, field, "invalid_type", "each ssh_keys entry must be a file path")
        )
        return None
    entry = raw_entry.strip()
    if _PEM_PRIVATE_KEY_HEADER_RE.search(entry):
        issues.append(
            ValidationIssue(
                line,
                field,
                "secret_in_batch",
                "private key material is forbidden in batch files",
            )
        )
        return None
    if _INLINE_SSH_PUBKEY_RE.match(entry):
        issues.append(
            ValidationIssue(
                line,
                field,
                "invalid_value",
                "ssh_keys must list public-key file paths, not inline key text",
            )
        )
        return None
    path = Path(entry)
    resolved = path.resolve() if path.is_absolute() else (base_dir / path).resolve()
    if not resolved.exists() or not resolved.is_file():
        if not require_exists:
            return resolved
        issues.append(
            ValidationIssue(
                line,
                field,
                "missing_file",
                f"SSH public key file is missing or not a regular file: {entry}",
            )
        )
        return None
    try:
        content = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        issues.append(
            ValidationIssue(
                line,
                field,
                "unreadable_file",
                f"cannot read SSH public key file {entry}: {exc}",
            )
        )
        return None
    if _PEM_PRIVATE_KEY_HEADER_RE.search(content):
        issues.append(
            ValidationIssue(
                line,
                field,
                "secret_in_batch",
                f"SSH key file contains a private key (public keys only): {entry}",
            )
        )
        return None
    valid_keys = 0
    for idx, raw_line in enumerate(content.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        tokens = stripped.split()
        # Allow optional OpenSSH key options prefix before the key algorithm.
        algo_idx = next(
            (pos for pos, tok in enumerate(tokens) if tok in _OPENSSH_PUBKEY_TYPES),
            None,
        )
        if algo_idx is None or algo_idx + 1 >= len(tokens):
            issues.append(
                ValidationIssue(
                    line,
                    field,
                    "invalid_value",
                    f"SSH public key file {entry} line {idx} is not a valid OpenSSH public key",
                )
            )
            return None
        key_b64 = tokens[algo_idx + 1]
        try:
            decoded = base64.b64decode(key_b64.encode("ascii"), validate=True)
        except (ValueError, UnicodeEncodeError):
            issues.append(
                ValidationIssue(
                    line,
                    field,
                    "invalid_value",
                    f"SSH public key file {entry} line {idx} has invalid base64 key data",
                )
            )
            return None
        if len(decoded) < 16:
            issues.append(
                ValidationIssue(
                    line,
                    field,
                    "invalid_value",
                    f"SSH public key file {entry} line {idx} key blob is too short",
                )
            )
            return None
        valid_keys += 1
    if valid_keys == 0:
        issues.append(
            ValidationIssue(
                line,
                field,
                "invalid_value",
                f"SSH public key file {entry} contains no public keys",
            )
        )
        return None
    return resolved


def _validate_station_env(
    raw: Any,
    *,
    field: str,
    line: int,
    line_map: Mapping[str, int],
    issues: list[ValidationIssue],
) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw, dict):
        issues.append(
            ValidationIssue(line, field, "invalid_type", "station_env must be a table of strings")
        )
        return ()
    out: list[tuple[str, str]] = []
    for key, val in sorted(raw.items()):
        entry_field = f"{field}.{key}"
        entry_line = line_map.get(entry_field, line)
        if _is_secret_key(key) or _value_looks_like_secret(val):
            issues.append(
                ValidationIssue(
                    entry_line,
                    entry_field,
                    "secret_in_batch",
                    "secrets are forbidden in station_env",
                )
            )
            continue
        if key not in ALLOWED_STATION_ENV_KEYS:
            issues.append(
                ValidationIssue(
                    entry_line,
                    entry_field,
                    "unknown_key",
                    f"unsupported station_env key {key!r}",
                )
            )
            continue
        if not isinstance(val, str) or "\n" in val or "\r" in val or "\x00" in val:
            issues.append(
                ValidationIssue(
                    entry_line,
                    entry_field,
                    "invalid_value",
                    "station_env values must be single-line strings",
                )
            )
            continue
        out.append((key, val))
    return tuple(out)


def _validate_hardware_table(
    raw: Any,
    *,
    field: str,
    line: int,
    line_map: Mapping[str, int],
    issues: list[ValidationIssue],
) -> dict[str, Any]:
    """Validate ``[defaults.hardware]`` or ``[stations.hardware]`` with exact line numbers."""
    if not isinstance(raw, dict):
        issues.append(ValidationIssue(line, field, "invalid_type", "hardware must be a TOML table"))
        return {}
    out: dict[str, Any] = {}
    for key, val in raw.items():
        entry_field = f"{field}.{key}"
        entry_line = line_map.get(entry_field, line)
        if key not in _HARDWARE_KEYS:
            if _is_secret_key(key) or _value_looks_like_secret(val):
                issues.append(
                    ValidationIssue(
                        entry_line,
                        entry_field,
                        "secret_in_batch",
                        "secrets are forbidden in hardware expectations",
                    )
                )
            else:
                issues.append(
                    ValidationIssue(
                        entry_line,
                        entry_field,
                        "unknown_key",
                        f"unknown hardware key {key!r}",
                    )
                )
            continue

        if key == "ram_gib_min":
            if isinstance(val, bool) or not isinstance(val, int):
                issues.append(
                    ValidationIssue(
                        entry_line, entry_field, "invalid_type", "ram_gib_min must be an integer"
                    )
                )
            elif val < 1 or val > 64:
                issues.append(
                    ValidationIssue(
                        entry_line,
                        entry_field,
                        "invalid_value",
                        f"ram_gib_min must be within 1..64, got {val}",
                    )
                )
            else:
                out["ram_gib_min"] = val
        elif key == "fan":
            if not isinstance(val, bool):
                issues.append(
                    ValidationIssue(
                        entry_line, entry_field, "invalid_type", "fan must be a boolean"
                    )
                )
            else:
                out["fan"] = val
        elif key == "medium":
            if not isinstance(val, str) or val not in _VALID_HARDWARE_MEDIA:
                issues.append(
                    ValidationIssue(
                        entry_line,
                        entry_field,
                        "invalid_value",
                        f"medium must be one of {sorted(_VALID_HARDWARE_MEDIA)}",
                    )
                )
            else:
                out["medium"] = val
        elif key == "power":
            if not isinstance(val, str) or val not in _VALID_HARDWARE_POWERS:
                issues.append(
                    ValidationIssue(
                        entry_line,
                        entry_field,
                        "invalid_value",
                        f"power must be one of {sorted(_VALID_HARDWARE_POWERS)}",
                    )
                )
            else:
                out["power"] = val
        elif key == "network":
            if not isinstance(val, list):
                issues.append(
                    ValidationIssue(
                        entry_line,
                        entry_field,
                        "invalid_type",
                        "network must be a list of interface kinds ('ethernet', 'wifi')",
                    )
                )
            else:
                seen_net: list[str] = []
                bad_net = False
                for item_idx, item in enumerate(val):
                    item_line = line_map.get(f"{entry_field}[{item_idx}]", entry_line)
                    if not isinstance(item, str) or item not in _VALID_HARDWARE_NETWORKS:
                        issues.append(
                            ValidationIssue(
                                item_line,
                                entry_field,
                                "invalid_value",
                                f"network entries must be one of "
                                f"{sorted(_VALID_HARDWARE_NETWORKS)}, got {item!r}",
                            )
                        )
                        bad_net = True
                    elif item in seen_net:
                        issues.append(
                            ValidationIssue(
                                item_line,
                                entry_field,
                                "duplicate",
                                f"duplicate network kind {item!r}",
                            )
                        )
                        bad_net = True
                    else:
                        seen_net.append(item)
                if not bad_net:
                    out["network"] = tuple(seen_net)
    return out


def _check_table_keys(
    table: Mapping[str, Any],
    *,
    prefix: str,
    allowed_keys: frozenset[str],
    table_line: int,
    line_map: Mapping[str, int],
    issues: list[ValidationIssue],
) -> None:
    for key, value in table.items():
        field = f"{prefix}.{key}" if prefix else key
        key_line = line_map.get(field, table_line)
        if key not in allowed_keys:
            if _is_secret_key(key) or _value_looks_like_secret(value):
                issues.append(
                    ValidationIssue(
                        key_line,
                        field,
                        "secret_in_batch",
                        "key looks like a secret; batch files hold secret references only",
                    )
                )
            else:
                issues.append(
                    ValidationIssue(key_line, field, "unknown_key", f"unknown key {key!r}")
                )
        elif (
            prefix != ""
            and key
            not in {
                "gateway_login",
                "wifi",
                "fleet_url",
                "update_url",
                "ssh_keys",
                "station_env",
                "hardware",
            }
            and _value_looks_like_secret(value)
        ):
            issues.append(
                ValidationIssue(
                    key_line,
                    field,
                    "secret_in_batch",
                    "value looks like a secret; batch files must not carry secrets",
                )
            )


def _extract_toml_error_line(exc: tomllib.TOMLDecodeError) -> int:
    match = re.search(r"at line (\d+)", str(exc))
    return int(match.group(1)) if match else 1


def _validate_update_mode(
    raw: Any,
    *,
    field: str,
    line: int,
    issues: list[ValidationIssue],
) -> Literal["auto", "notify", "manual"] | None:
    if not isinstance(raw, str) or raw not in VALID_UPDATE_MODES:
        issues.append(
            ValidationIssue(
                line,
                field,
                "invalid_value",
                f"update_mode must be one of {sorted(VALID_UPDATE_MODES)}",
            )
        )
        return None
    if raw == "auto":
        return "auto"
    if raw == "notify":
        return "notify"
    return "manual"


def _validate_update_window(
    raw: Any,
    *,
    field: str,
    line: int,
    issues: list[ValidationIssue],
) -> str | None:
    if not isinstance(raw, str):
        issues.append(
            ValidationIssue(
                line, field, "invalid_type", "update_window must be an 'HH:MM-HH:MM' string"
            )
        )
        return None
    cleaned = raw.strip()
    match = _UPDATE_WINDOW_RE.fullmatch(cleaned)
    if match is None:
        issues.append(
            ValidationIssue(
                line,
                field,
                "invalid_value",
                f"invalid update_window {raw!r} (expected HH:MM-HH:MM)",
            )
        )
        return None
    sh = int(match.group("sh"))
    sm = int(match.group("sm"))
    eh = int(match.group("eh"))
    em = int(match.group("em"))
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        issues.append(
            ValidationIssue(
                line,
                field,
                "invalid_value",
                f"out-of-range time in update_window {raw!r}",
            )
        )
        return None
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m == end_m:
        issues.append(
            ValidationIssue(
                line,
                field,
                "invalid_value",
                f"update_window {raw!r} must have non-zero length",
            )
        )
        return None
    duration = (24 * 60 - start_m + end_m) if end_m < start_m else (end_m - start_m)
    if duration < 30:
        issues.append(
            ValidationIssue(
                line,
                field,
                "invalid_value",
                f"update_window {raw!r} must be at least 30 minutes long "
                "(client requires >= 20 minutes remaining)",
            )
        )
        return None
    return cleaned


def _validate_shared_fields(
    source: Mapping[str, Any],
    *,
    prefix: str,
    table_line: int,
    line_map: Mapping[str, int],
    base_dir: Path,
    known_profiles: Set[str] | None,
    max_microphones: int | None,
    issues: list[ValidationIssue],
    require_external_files: bool = True,
) -> dict[str, Any]:
    """Validate any station/defaults keys present in *source* and return normalized values."""
    out: dict[str, Any] = {}

    if "latitude" in source:
        raw_lat = source["latitude"]
        ln = line_map.get(f"{prefix}.latitude", table_line)
        if (
            isinstance(raw_lat, bool)
            or not isinstance(raw_lat, (int, float))
            or not math.isfinite(float(raw_lat))
        ):
            issues.append(
                ValidationIssue(ln, f"{prefix}.latitude", "invalid_type", "must be a finite number")
            )
        elif not (-90.0 <= float(raw_lat) <= 90.0):
            issues.append(
                ValidationIssue(
                    ln, f"{prefix}.latitude", "invalid_value", "must be within [-90, 90]"
                )
            )
        else:
            out["latitude"] = float(raw_lat)

    if "longitude" in source:
        raw_lon = source["longitude"]
        ln = line_map.get(f"{prefix}.longitude", table_line)
        if (
            isinstance(raw_lon, bool)
            or not isinstance(raw_lon, (int, float))
            or not math.isfinite(float(raw_lon))
        ):
            issues.append(
                ValidationIssue(
                    ln, f"{prefix}.longitude", "invalid_type", "must be a finite number"
                )
            )
        elif not (-180.0 <= float(raw_lon) <= 180.0):
            issues.append(
                ValidationIssue(
                    ln, f"{prefix}.longitude", "invalid_value", "must be within [-180, 180]"
                )
            )
        else:
            out["longitude"] = float(raw_lon)

    if "timezone" in source:
        raw_tz = source["timezone"]
        ln = line_map.get(f"{prefix}.timezone", table_line)
        if not isinstance(raw_tz, str) or not raw_tz.strip():
            issues.append(
                ValidationIssue(
                    ln, f"{prefix}.timezone", "invalid_type", "must be a non-empty IANA timezone"
                )
            )
        elif raw_tz not in _VALID_TIMEZONES:
            issues.append(
                ValidationIssue(
                    ln,
                    f"{prefix}.timezone",
                    "invalid_value",
                    f"unknown IANA timezone {raw_tz!r}",
                )
            )
        else:
            out["timezone"] = raw_tz

    if "language" in source:
        raw_lang = source["language"]
        ln = line_map.get(f"{prefix}.language", table_line)
        if not isinstance(raw_lang, str) or raw_lang not in SUPPORTED_LANGUAGES:
            issues.append(
                ValidationIssue(
                    ln,
                    f"{prefix}.language",
                    "invalid_value",
                    f"unsupported language {raw_lang!r} (supported: {sorted(SUPPORTED_LANGUAGES)})",
                )
            )
        else:
            out["language"] = raw_lang

    if "microphone_profile" in source:
        raw_prof = source["microphone_profile"]
        ln = line_map.get(f"{prefix}.microphone_profile", table_line)
        if not isinstance(raw_prof, str) or not raw_prof.strip():
            issues.append(
                ValidationIssue(
                    ln,
                    f"{prefix}.microphone_profile",
                    "invalid_type",
                    "must be a non-empty profile slug string",
                )
            )
        elif known_profiles is not None and raw_prof not in known_profiles:
            issues.append(
                ValidationIssue(
                    ln,
                    f"{prefix}.microphone_profile",
                    "invalid_value",
                    f"profile slug {raw_prof!r} not in bundle release "
                    f"(known: {sorted(known_profiles)})",
                )
            )
        else:
            out["microphone_profile"] = raw_prof

    if "microphones_expected" in source:
        raw_mics = source["microphones_expected"]
        ln = line_map.get(f"{prefix}.microphones_expected", table_line)
        if isinstance(raw_mics, bool) or not isinstance(raw_mics, int):
            issues.append(
                ValidationIssue(
                    ln,
                    f"{prefix}.microphones_expected",
                    "invalid_type",
                    "must be an integer",
                )
            )
        elif raw_mics < 0 or (max_microphones is not None and raw_mics > max_microphones):
            limit_desc = f"0..{max_microphones}" if max_microphones is not None else ">= 0"
            issues.append(
                ValidationIssue(
                    ln,
                    f"{prefix}.microphones_expected",
                    "invalid_value",
                    f"must be within {limit_desc}, got {raw_mics}",
                )
            )
        else:
            out["microphones_expected"] = raw_mics

    if "wifi" in source:
        ln = line_map.get(f"{prefix}.wifi", table_line)
        wifi_ref = _validate_secret_ref_field(
            source["wifi"], field=f"{prefix}.wifi", line=ln, issues=issues
        )
        if wifi_ref is not None:
            out["wifi"] = wifi_ref

    if "wifi_country" in source:
        raw_cc = source["wifi_country"]
        ln = line_map.get(f"{prefix}.wifi_country", table_line)
        if not isinstance(raw_cc, str) or not _WIFI_COUNTRY_RE.fullmatch(raw_cc):
            issues.append(
                ValidationIssue(
                    ln,
                    f"{prefix}.wifi_country",
                    "invalid_value",
                    "must be a two-letter uppercase ISO 3166-1 alpha-2 country code (e.g. 'DE')",
                )
            )
        else:
            out["wifi_country"] = raw_cc

    if "gateway_login" in source:
        ln = line_map.get(f"{prefix}.gateway_login", table_line)
        gw_ref = _validate_secret_ref_field(
            source["gateway_login"], field=f"{prefix}.gateway_login", line=ln, issues=issues
        )
        if gw_ref is not None:
            out["gateway_login"] = gw_ref

    if "ssh_keys" in source:
        raw_keys = source["ssh_keys"]
        ln = line_map.get(f"{prefix}.ssh_keys", table_line)
        if not isinstance(raw_keys, list):
            issues.append(
                ValidationIssue(
                    ln, f"{prefix}.ssh_keys", "invalid_type", "must be a list of file paths"
                )
            )
        else:
            resolved_keys: list[Path] = []
            for item_idx, item in enumerate(raw_keys):
                item_line = line_map.get(f"{prefix}.ssh_keys[{item_idx}]", ln)
                resolved = _validate_ssh_key_file(
                    item,
                    base_dir=base_dir,
                    field=f"{prefix}.ssh_keys",
                    line=item_line,
                    issues=issues,
                    require_exists=require_external_files,
                )
                if resolved is not None:
                    resolved_keys.append(resolved)
            out["ssh_keys"] = tuple(resolved_keys)

    if "network_helper" in source:
        raw_nh = source["network_helper"]
        ln = line_map.get(f"{prefix}.network_helper", table_line)
        if not isinstance(raw_nh, bool):
            issues.append(
                ValidationIssue(ln, f"{prefix}.network_helper", "invalid_type", "must be a boolean")
            )
        else:
            out["network_helper"] = raw_nh

    if "station_env" in source:
        ln = line_map.get(f"{prefix}.station_env", table_line)
        out["station_env"] = _validate_station_env(
            source["station_env"],
            field=f"{prefix}.station_env",
            line=ln,
            line_map=line_map,
            issues=issues,
        )

    if "hardware" in source:
        ln = line_map.get(f"{prefix}.hardware", table_line)
        out["hardware"] = _validate_hardware_table(
            source["hardware"],
            field=f"{prefix}.hardware",
            line=ln,
            line_map=line_map,
            issues=issues,
        )

    if "update_mode" in source:
        ln = line_map.get(f"{prefix}.update_mode", table_line)
        parsed_mode = _validate_update_mode(
            source["update_mode"], field=f"{prefix}.update_mode", line=ln, issues=issues
        )
        if parsed_mode is not None:
            out["update_mode"] = parsed_mode

    if "update_window" in source:
        ln = line_map.get(f"{prefix}.update_window", table_line)
        parsed_win = _validate_update_window(
            source["update_window"], field=f"{prefix}.update_window", line=ln, issues=issues
        )
        if parsed_win is not None:
            out["update_window"] = parsed_win

    return out


def extract_batch_id(batch_path: Path) -> str | None:
    """Return ``[batch].id`` if present as a valid string, even when other fields fail."""
    if not batch_path.exists() or not batch_path.is_file():
        return None
    try:
        raw_doc = tomllib.loads(batch_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    raw_batch = raw_doc.get("batch")
    if not isinstance(raw_batch, dict):
        return None
    raw_id = raw_batch.get("id")
    if isinstance(raw_id, str) and _SLUG_ID_RE.fullmatch(raw_id):
        return raw_id
    return None


def extract_bundle_reference(batch_path: Path) -> tuple[Path | None, str | None]:
    """Return ``(resolved_bundle_path, optional_valid_sha256)`` even if other fields have errors."""
    if not batch_path.exists() or not batch_path.is_file():
        return None, None
    try:
        raw_doc = tomllib.loads(batch_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None, None
    raw_batch = raw_doc.get("batch")
    if not isinstance(raw_batch, dict):
        return None, None
    raw_bundle = raw_batch.get("bundle")
    bundle_path: Path | None = None
    if isinstance(raw_bundle, str) and raw_bundle.strip():
        cand = Path(raw_bundle.strip())
        base_dir = batch_path.resolve().parent
        resolved = cand.resolve() if cand.is_absolute() else (base_dir / cand).resolve()
        if resolved.exists() and resolved.is_file():
            bundle_path = resolved
    raw_sha = raw_batch.get("bundle_sha256")
    sha = raw_sha if isinstance(raw_sha, str) and _SHA256_RE.fullmatch(raw_sha) else None
    return bundle_path, sha


def extract_bundle_reference_lines(batch_path: Path) -> tuple[int, int]:
    """Return 1-based ``(batch.bundle line, batch.bundle_sha256 line)`` for diagnostics (L8)."""
    if not batch_path.exists() or not batch_path.is_file():
        return 1, 1
    try:
        line_map = _scan_toml_lines(batch_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return 1, 1
    batch_line = line_map.get("batch", 1)
    bundle_line = line_map.get("batch.bundle", batch_line)
    sha_line = line_map.get("batch.bundle_sha256", bundle_line)
    return bundle_line, sha_line


def parse_and_validate_batch(
    batch_path: Path,
    *,
    known_profiles: Set[str] | None = None,
    max_microphones: int | None = None,
    ledger_used_names: Set[str] | None = None,
    ledger_used_hosts: Set[str] | None = None,
    require_external_files: bool = True,
) -> tuple[BatchSpec | None, list[ValidationIssue]]:
    """Parse and validate a TOML batch file, returning ``(spec_or_none, all_issues)``."""
    issues: list[ValidationIssue] = []
    if not batch_path.exists() or not batch_path.is_file():
        return None, [
            ValidationIssue(1, "batch", "missing_file", f"batch file not found: {batch_path}")
        ]
    try:
        text = batch_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, [
            ValidationIssue(1, "batch", "unreadable_file", f"cannot read batch file: {exc}")
        ]

    line_map = _scan_toml_lines(text)
    try:
        raw_doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return None, [
            ValidationIssue(
                _extract_toml_error_line(exc),
                "batch",
                "toml_syntax",
                f"invalid TOML syntax: {exc}",
            )
        ]

    _check_table_keys(
        raw_doc,
        prefix="",
        allowed_keys=_TOP_LEVEL_KEYS,
        table_line=1,
        line_map=line_map,
        issues=issues,
    )

    base_dir = batch_path.resolve().parent

    # ── [batch] ──────────────────────────────────────────────────────────────
    batch_id: str | None = None
    bundle_path: Path | None = None
    bundle_sha256: str | None = None
    fleet_url: str | None = None
    group = "default"
    update_channel = "stable"
    update_url = DEFAULT_UPDATE_URL
    explicit_update_url = False
    explicit_update_mode: Literal["auto", "notify", "manual"] | None = None
    update_window = DEFAULT_UPDATE_WINDOW

    raw_batch = raw_doc.get("batch")
    batch_line = line_map.get("batch", 1)
    if not isinstance(raw_batch, dict):
        issues.append(
            ValidationIssue(
                batch_line, "batch", "missing_section", "missing required [batch] table"
            )
        )
    else:
        _check_table_keys(
            raw_batch,
            prefix="batch",
            allowed_keys=_BATCH_KEYS,
            table_line=batch_line,
            line_map=line_map,
            issues=issues,
        )
        raw_id = raw_batch.get("id")
        id_line = line_map.get("batch.id", batch_line)
        if not isinstance(raw_id, str) or not _SLUG_ID_RE.fullmatch(raw_id):
            issues.append(
                ValidationIssue(
                    id_line,
                    "batch.id",
                    "invalid_value",
                    "required; must match [a-z0-9-]{1,40}",
                )
            )
        else:
            batch_id = raw_id

        raw_bundle = raw_batch.get("bundle")
        bundle_line = line_map.get("batch.bundle", batch_line)
        if not isinstance(raw_bundle, str) or not raw_bundle.strip():
            issues.append(
                ValidationIssue(
                    bundle_line, "batch.bundle", "invalid_value", "required path to slot bundle"
                )
            )
        else:
            cand = Path(raw_bundle.strip())
            resolved_bundle = cand.resolve() if cand.is_absolute() else (base_dir / cand).resolve()
            if require_external_files and (
                not resolved_bundle.exists() or not resolved_bundle.is_file()
            ):
                issues.append(
                    ValidationIssue(
                        bundle_line,
                        "batch.bundle",
                        "missing_file",
                        f"slot bundle file not found: {raw_bundle}",
                    )
                )
            else:
                bundle_path = resolved_bundle

        if "bundle_sha256" in raw_batch:
            raw_sha = raw_batch["bundle_sha256"]
            sha_line = line_map.get("batch.bundle_sha256", batch_line)
            if not isinstance(raw_sha, str) or not _SHA256_RE.fullmatch(raw_sha):
                issues.append(
                    ValidationIssue(
                        sha_line,
                        "batch.bundle_sha256",
                        "invalid_value",
                        "must be 64 lowercase hexadecimal characters",
                    )
                )
            else:
                bundle_sha256 = raw_sha

        if "fleet_url" in raw_batch:
            fleet_url = _validate_https_url(
                raw_batch["fleet_url"],
                field="batch.fleet_url",
                line=line_map.get("batch.fleet_url", batch_line),
                issues=issues,
            )

        if "group" in raw_batch:
            raw_group = raw_batch["group"]
            group_line = line_map.get("batch.group", batch_line)
            if not isinstance(raw_group, str) or not _SLUG_ID_RE.fullmatch(raw_group):
                issues.append(
                    ValidationIssue(
                        group_line,
                        "batch.group",
                        "invalid_value",
                        "must match [a-z0-9-]{1,40}",
                    )
                )
            else:
                group = raw_group

        if "update_channel" in raw_batch:
            raw_ch = raw_batch["update_channel"]
            ch_line = line_map.get("batch.update_channel", batch_line)
            if not isinstance(raw_ch, str) or raw_ch not in VALID_UPDATE_CHANNELS:
                issues.append(
                    ValidationIssue(
                        ch_line,
                        "batch.update_channel",
                        "invalid_value",
                        f"must be one of {sorted(VALID_UPDATE_CHANNELS)}",
                    )
                )
            else:
                update_channel = raw_ch

        if "update_url" in raw_batch:
            explicit_update_url = True
            parsed_update = _validate_https_url(
                raw_batch["update_url"],
                field="batch.update_url",
                line=line_map.get("batch.update_url", batch_line),
                issues=issues,
            )
            if parsed_update is not None:
                update_url = parsed_update

        if "update_mode" in raw_batch:
            explicit_update_mode = _validate_update_mode(
                raw_batch["update_mode"],
                field="batch.update_mode",
                line=line_map.get("batch.update_mode", batch_line),
                issues=issues,
            )

        if "update_window" in raw_batch:
            parsed_window = _validate_update_window(
                raw_batch["update_window"],
                field="batch.update_window",
                line=line_map.get("batch.update_window", batch_line),
                issues=issues,
            )
            if parsed_window is not None:
                update_window = parsed_window

    # ── [defaults] ───────────────────────────────────────────────────────────
    defaults_vals: dict[str, Any] = {}
    if "defaults" in raw_doc:
        raw_defaults = raw_doc["defaults"]
        defaults_line = line_map.get("defaults", 1)
        if not isinstance(raw_defaults, dict):
            issues.append(
                ValidationIssue(defaults_line, "defaults", "invalid_type", "must be a TOML table")
            )
        else:
            _check_table_keys(
                raw_defaults,
                prefix="defaults",
                allowed_keys=_DEFAULTS_KEYS,
                table_line=defaults_line,
                line_map=line_map,
                issues=issues,
            )
            defaults_vals = _validate_shared_fields(
                raw_defaults,
                prefix="defaults",
                table_line=defaults_line,
                line_map=line_map,
                base_dir=base_dir,
                known_profiles=known_profiles,
                max_microphones=max_microphones,
                issues=issues,
                require_external_files=require_external_files,
            )

    # ── [[stations]] ─────────────────────────────────────────────────────────
    raw_stations = raw_doc.get("stations")
    stations_line = line_map.get("stations", 1)
    stations_out: list[StationSpec] = []
    seen_names: dict[str, int] = {}
    seen_hosts: dict[str, int] = {}

    if not isinstance(raw_stations, list) or len(raw_stations) == 0:
        issues.append(
            ValidationIssue(
                stations_line,
                "stations",
                "missing_section",
                "at least one [[stations]] entry is required",
            )
        )
    else:
        for idx, raw_station in enumerate(raw_stations):
            prefix = f"stations[{idx}]"
            st_line = line_map.get(prefix, stations_line)
            if not isinstance(raw_station, dict):
                issues.append(
                    ValidationIssue(
                        st_line, prefix, "invalid_type", "station entry must be a table"
                    )
                )
                continue

            _check_table_keys(
                raw_station,
                prefix=prefix,
                allowed_keys=_STATION_KEYS,
                table_line=st_line,
                line_map=line_map,
                issues=issues,
            )

            st_vals = _validate_shared_fields(
                raw_station,
                prefix=prefix,
                table_line=st_line,
                line_map=line_map,
                base_dir=base_dir,
                known_profiles=known_profiles,
                max_microphones=max_microphones,
                issues=issues,
                require_external_files=require_external_files,
            )

            # Name (required, 1..100 chars trimmed, no Cc/Cf control chars, unique)
            name_val: str | None = None
            raw_name = raw_station.get("name")
            name_line = line_map.get(f"{prefix}.name", st_line)
            if not isinstance(raw_name, str):
                issues.append(
                    ValidationIssue(
                        name_line, f"{prefix}.name", "invalid_value", "required station name"
                    )
                )
            else:
                trimmed = raw_name.strip()
                if not (1 <= len(trimmed) <= 100):
                    issues.append(
                        ValidationIssue(
                            name_line,
                            f"{prefix}.name",
                            "invalid_value",
                            "station name must be 1 to 100 characters after trimming",
                        )
                    )
                elif _has_control_or_format_chars(trimmed):
                    issues.append(
                        ValidationIssue(
                            name_line,
                            f"{prefix}.name",
                            "invalid_format",
                            "station name must not contain control or invisible format characters",
                        )
                    )
                else:
                    if trimmed in seen_names:
                        issues.append(
                            ValidationIssue(
                                name_line,
                                f"{prefix}.name",
                                "duplicate",
                                f"duplicate station name {trimmed!r} "
                                f"(first defined at line {seen_names[trimmed]})",
                            )
                        )
                    else:
                        seen_names[trimmed] = name_line
                    if ledger_used_names is not None and trimmed in ledger_used_names:
                        issues.append(
                            ValidationIssue(
                                name_line,
                                f"{prefix}.name",
                                "already_written",
                                f"station name {trimmed!r} is already written in the ledger",
                            )
                        )
                    name_val = trimmed

            # Host (optional; derived from name if absent; valid hostname <=63 chars; unique)
            host_val: str | None = None
            host_line = line_map.get(f"{prefix}.host", st_line)
            if "host" in raw_station:
                raw_host = raw_station["host"]
                if (
                    not isinstance(raw_host, str)
                    or len(raw_host) > 63
                    or not _HOSTNAME_RE.fullmatch(raw_host)
                ):
                    issues.append(
                        ValidationIssue(
                            host_line,
                            f"{prefix}.host",
                            "invalid_value",
                            "must be a valid hostname (<= 63 chars, [a-zA-Z0-9.-])",
                        )
                    )
                else:
                    host_val = raw_host
            elif name_val is not None:
                derived = derive_host_from_name(name_val)
                if derived is None:
                    issues.append(
                        ValidationIssue(
                            name_line,
                            f"{prefix}.host",
                            "invalid_value",
                            "cannot derive a valid ASCII hostname from station name; set host",
                        )
                    )
                else:
                    host_val = derived

            if host_val is not None:
                host_key = host_val.lower()
                if host_key in seen_hosts:
                    issues.append(
                        ValidationIssue(
                            host_line,
                            f"{prefix}.host",
                            "duplicate",
                            f"duplicate host {host_val!r} "
                            f"(first defined at line {seen_hosts[host_key]})",
                        )
                    )
                else:
                    seen_hosts[host_key] = host_line
                if ledger_used_hosts is not None and host_key in {
                    h.lower() for h in ledger_used_hosts
                }:
                    issues.append(
                        ValidationIssue(
                            host_line,
                            f"{prefix}.host",
                            "already_written",
                            f"host {host_val!r} is already written in the ledger",
                        )
                    )

            # Merge defaults with station overrides (only valid parsed fields)
            merged: dict[str, Any] = dict(defaults_vals)
            merged.update(st_vals)

            merged_hw: dict[str, Any] = {}
            if isinstance(defaults_vals.get("hardware"), dict):
                merged_hw.update(defaults_vals["hardware"])
            if isinstance(st_vals.get("hardware"), dict):
                merged_hw.update(st_vals["hardware"])

            lat: float | None = merged.get("latitude")
            lon: float | None = merged.get("longitude")
            has_lat_key = "latitude" in raw_station or (
                isinstance(raw_doc.get("defaults"), dict) and "latitude" in raw_doc["defaults"]
            )
            has_lon_key = "longitude" in raw_station or (
                isinstance(raw_doc.get("defaults"), dict) and "longitude" in raw_doc["defaults"]
            )
            if (lat is None) != (lon is None) and not (has_lat_key and has_lon_key):
                missing_part = "longitude" if lat is not None else "latitude"
                issues.append(
                    ValidationIssue(
                        st_line,
                        f"{prefix}.{missing_part}",
                        "missing_pair",
                        "latitude and longitude must be set together",
                    )
                )

            wifi_ref: str | None = merged.get("wifi")
            wifi_country: str | None = merged.get("wifi_country")
            wifi_country_present = "wifi_country" in raw_station or (
                isinstance(raw_doc.get("defaults"), dict) and "wifi_country" in raw_doc["defaults"]
            )
            if wifi_ref is not None and wifi_country is None and not wifi_country_present:
                issues.append(
                    ValidationIssue(
                        line_map.get(f"{prefix}.wifi", st_line),
                        f"{prefix}.wifi_country",
                        "missing_required",
                        "wifi_country is required whenever wifi is set",
                    )
                )

            wifi_present = "wifi" in raw_station or (
                isinstance(raw_doc.get("defaults"), dict) and "wifi" in raw_doc["defaults"]
            )
            explicit_hw_net = merged_hw.get("network")
            if (
                isinstance(explicit_hw_net, tuple)
                and "wifi" in explicit_hw_net
                and wifi_ref is None
                and not wifi_present
            ):
                net_line = line_map.get(
                    f"{prefix}.hardware.network",
                    line_map.get("defaults.hardware.network", st_line),
                )
                issues.append(
                    ValidationIssue(
                        net_line,
                        f"{prefix}.hardware.network",
                        "missing_required",
                        "hardware.network expects 'wifi' but no wifi profile is configured",
                    )
                )

            gw_login: str | None = merged.get("gateway_login")
            gw_present = "gateway_login" in raw_station or (
                isinstance(raw_doc.get("defaults"), dict) and "gateway_login" in raw_doc["defaults"]
            )
            if gw_login is None and not gw_present:
                issues.append(
                    ValidationIssue(
                        st_line,
                        f"{prefix}.gateway_login",
                        "missing_required",
                        "gateway_login is required (there is no default login)",
                    )
                )

            if name_val is not None and host_val is not None and gw_login is not None:
                default_net: tuple[str, ...] = (
                    ("ethernet", "wifi") if wifi_ref is not None else ("ethernet",)
                )
                hw_spec = HardwareExpectation(
                    ram_gib_min=int(merged_hw.get("ram_gib_min", 4)),
                    fan=bool(merged_hw.get("fan", True)),
                    medium=merged_hw.get("medium", "any"),
                    network=tuple(merged_hw.get("network", default_net)),
                    power=merged_hw.get("power", "supply"),
                )
                stations_out.append(
                    StationSpec(
                        index=idx,
                        line=st_line,
                        name=name_val,
                        host=host_val,
                        latitude=lat,
                        longitude=lon,
                        timezone=merged.get("timezone"),
                        language=merged.get("language", "en"),
                        microphone_profile=merged.get("microphone_profile"),
                        microphones_expected=merged.get("microphones_expected", 1),
                        wifi=wifi_ref,
                        wifi_country=wifi_country,
                        gateway_login=gw_login,
                        ssh_keys=merged.get("ssh_keys", ()),
                        network_helper=merged.get("network_helper", False),
                        station_env=merged.get("station_env", ()),
                        hardware=hw_spec,
                        update_mode=merged.get("update_mode"),
                        update_window=merged.get("update_window"),
                    )
                )

    issues.sort(key=lambda item: (item.line, item.field, item.code))
    if issues or batch_id is None or bundle_path is None:
        return None, issues

    # R11: update_mode defaults to 'auto' with fleet_url or explicit update_url, else 'manual'.
    effective_update_mode: Literal["auto", "notify", "manual"] = (
        explicit_update_mode
        if explicit_update_mode is not None
        else ("auto" if (fleet_url is not None or explicit_update_url) else "manual")
    )

    return (
        BatchSpec(
            source_path=batch_path.resolve(),
            batch_id=batch_id,
            bundle_path=bundle_path,
            bundle_sha256=bundle_sha256,
            fleet_url=fleet_url,
            group=group,
            update_channel=update_channel,
            update_url=update_url,
            stations=tuple(stations_out),
            update_mode=effective_update_mode,
            update_window=update_window,
        ),
        [],
    )
