"""Schema for a signed A/B slot update bundle manifest (ADR-0044 §5.4).

Each slot update bundle archive contains ``manifest.json``, its detached CMS
signature ``manifest.json.cms``, and compressed ``boot.img.zst`` and
``root.img.zst`` partition images.  ``manifest.json`` is validated against
:class:`SlotBundleManifest` before anything is written to the inactive slot.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from .analysis_models import SHA256_PATTERN
from .release import RELATIVE_PATH_PATTERN, SEMVER_PATTERN

#: Highest ``contract_version`` major version supported by this reader/writer.
SLOT_BUNDLE_CONTRACT_VERSION = 1

#: Optional ``kind`` value inside a ``slot-bundle`` manifest (added in 1.1.0, ADR-0044 §6 D3).
SLOT_BUNDLE_KIND: Literal["silvasonic-slot-bundle"] = "silvasonic-slot-bundle"

#: Default target hardware platform for Raspberry Pi 5 stations (ADR-0044 §5.4).
DEFAULT_SLOT_PLATFORM = "rpi5-arm64"

#: Lowercase hardware-line platform identifier (e.g. ``rpi5-arm64``, ``vm-x86_64``).
#: Uses ASCII classes without lookarounds for Python/JSON Schema/Rust regex parity.
SLOT_PLATFORM_PATTERN = r"^[a-z0-9]+(?:[-_][a-z0-9]+)+$"

_RFC3339_RE = re.compile(
    r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:[Zz]|[+-][0-9]{2}:[0-9]{2})\Z"
)


def _reject_non_rfc3339_timestamp(value: Any) -> Any:
    """Reject non-RFC-3339 timestamps so Pydantic matches JSON Schema and stdlib validation."""
    if value is None or isinstance(value, datetime):
        return value
    if not isinstance(value, str) or _RFC3339_RE.fullmatch(value) is None:
        msg = "timestamp must be an RFC 3339 date-time string"
        raise ValueError(msg)
    return value


class SlotImageSpec(BaseModel):
    """Uncompressed size and SHA-256 digest of one slot partition image."""

    size_bytes: StrictInt = Field(
        ge=1,
        description="Exact uncompressed image size in bytes written to and verified from the slot",
    )
    sha256: StrictStr = Field(
        pattern=SHA256_PATTERN,
        description=(
            "Expected SHA-256 hex digest of the uncompressed image (64 lowercase hex digits)"
        ),
    )


class SlotBundleModelRef(BaseModel):
    """A pinned ML model file that must already be present on ``data`` at its expected hash."""

    id: StrictStr = Field(
        min_length=1,
        max_length=128,
        description="Stable model asset identifier",
    )
    path: StrictStr = Field(
        min_length=1,
        max_length=512,
        pattern=RELATIVE_PATH_PATTERN,
        description="Relative POSIX path below <data_root>/models/",
    )
    sha256: StrictStr = Field(
        pattern=SHA256_PATTERN,
        description=(
            "Expected SHA-256 hex digest of the model file on data (64 lowercase hex digits)"
        ),
    )
    size_bytes: StrictInt | None = Field(
        default=None,
        ge=1,
        description="Optional expected file size in bytes",
    )


class SlotBundleManifest(BaseModel):
    """Signed manifest (``manifest.json``) inside a Silvasonic A/B slot bundle (ADR-0044 §5.4)."""

    contract_version: StrictInt = Field(
        default=1,
        ge=1,
        description=(
            "Major version of the slot-bundle contract (absent means 1). "
            "Readers refuse only a higher major version."
        ),
    )
    kind: Literal["silvasonic-slot-bundle"] | None = Field(
        default=None,
        description=(
            "Optional document type discriminator ('silvasonic-slot-bundle'). "
            "Added in slot-bundle 1.1.0 so bundles and update channels sharing one CA "
            "cannot be substituted for one another; bundles without it remain valid."
        ),
    )
    release: StrictStr = Field(
        pattern=SEMVER_PATTERN,
        description=(
            "Semantic version of the Silvasonic release inside this slot image "
            "(e.g. '0.14.0+a1b2c3d4')"
        ),
    )
    platform: StrictStr = Field(
        min_length=3,
        max_length=64,
        pattern=SLOT_PLATFORM_PATTERN,
        description="Target hardware platform identifier (e.g. 'rpi5-arm64')",
    )
    built_at: AwareDatetime = Field(
        description="UTC RFC 3339 build timestamp of the slot bundle",
    )
    schema_head: StrictInt = Field(
        ge=1,
        description="SQLite PRAGMA user_version schema head shipped by this slot image",
    )
    boot: SlotImageSpec = Field(
        description="Uncompressed size and SHA-256 of boot.img (FAT32 boot partition)",
    )
    root: SlotImageSpec = Field(
        description="Uncompressed size and SHA-256 of root.img (ext4 read-only root partition)",
    )
    models: list[SlotBundleModelRef] = Field(
        default_factory=list,
        description="Pinned ML models required on data before this bundle may be installed",
    )

    @field_validator("built_at", mode="before")
    @classmethod
    def _validate_built_at_type(cls, value: Any) -> Any:
        return _reject_non_rfc3339_timestamp(value)

    @model_validator(mode="after")
    def _validate_unique_models(self) -> SlotBundleManifest:
        seen_ids: set[str] = set()
        seen_paths: set[str] = set()
        for model in self.models:
            if model.id in seen_ids:
                msg = f"duplicate model id in slot bundle manifest: {model.id!r}"
                raise ValueError(msg)
            if model.path in seen_paths:
                msg = f"duplicate model path in slot bundle manifest: {model.path!r}"
                raise ValueError(msg)
            seen_ids.add(model.id)
            seen_paths.add(model.path)
        return self
