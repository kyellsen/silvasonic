"""Schema and wave rule for signed static update channels (ADR-0044 §6).

Each channel file published at ``v1/<platform>/<channel>.json`` is a single JSON
envelope (:class:`UpdateChannelEnvelope`) carrying base64-encoded payload bytes
and their detached DER CMS signature.  The signed payload conforms to
:class:`UpdateChannelPayload` (contract ``update-channel`` ``1.0.0``).

Because bundles and channels verify against the same CA keyring with
``-purpose any``, the payload carries a required ``kind`` discriminator
(``"silvasonic-update-channel"``) alongside ``platform`` and ``channel`` to
prevent cross-type or cross-channel substitution (D3).
"""

from __future__ import annotations

import hashlib
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    GetJsonSchemaHandler,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema

from .analysis_models import SHA256_PATTERN
from .fleet import STATION_GROUP_PATTERN
from .release import RELATIVE_PATH_PATTERN, SEMVER_PATTERN
from .slot_bundle import SLOT_PLATFORM_PATTERN, _reject_non_rfc3339_timestamp

#: Highest ``contract_version`` major version supported by this reader/writer.
UPDATE_CHANNEL_CONTRACT_VERSION = 1

#: Required ``kind`` value inside every signed ``update-channel`` payload (D3).
UPDATE_CHANNEL_KIND: Literal["silvasonic-update-channel"] = "silvasonic-update-channel"

#: Valid channel name pattern (e.g. ``stable``, ``beta``, ``nightly``).
UPDATE_CHANNEL_NAME_PATTERN = r"^[a-z0-9-]{1,40}$"

#: BCP-47-like language tag for short release notes (ASCII, portable regex).
UPDATE_CHANNEL_NOTE_LANG_PATTERN = r"^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$"

#: Default validity window of a published channel in days (D4).
DEFAULT_CHANNEL_VALIDITY_DAYS = 180

#: Highest ``sequence``: the largest integer every JSON reader holds exactly (2**53 - 1).
MAX_CHANNEL_SEQUENCE = 9_007_199_254_740_991

#: Maximum length of a single localized release note string.
MAX_CHANNEL_NOTE_LENGTH = 500


class _NoteMapSchema:
    """Export ``notes`` with ``propertyNames`` + value bounds so JSON Schema matches Pydantic."""

    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        core_schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> JsonSchemaValue:
        _ = handler(core_schema)
        return {
            "type": "object",
            "propertyNames": {"type": "string", "pattern": UPDATE_CHANNEL_NOTE_LANG_PATTERN},
            "additionalProperties": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_CHANNEL_NOTE_LENGTH,
            },
        }


class UpdateChannelBundle(BaseModel):
    """Reference to the signed slot bundle served relative to ``v1/<platform>/``."""

    path: StrictStr = Field(
        min_length=1,
        max_length=512,
        pattern=RELATIVE_PATH_PATTERN,
        description=(
            "Relative POSIX path below v1/<platform>/ (no leading slash, no '..' or '.', "
            "no URI scheme), e.g. 'bundles/silvasonic-0.14.0-rpi5-arm64-abcdef012345.slot.tar'"
        ),
    )
    size_bytes: StrictInt = Field(
        ge=1,
        description="Exact byte size of the referenced slot bundle file",
    )
    sha256: StrictStr = Field(
        pattern=SHA256_PATTERN,
        description="SHA-256 hex digest of the whole slot bundle file (64 lowercase hex digits)",
    )


class UpdateChannelRollout(BaseModel):
    """Staged rollout wave parameters evaluated locally by each station (D5)."""

    groups: list[Annotated[StrictStr, Field(pattern=STATION_GROUP_PATTERN)]] = Field(
        default_factory=list,
        description=(
            "Station groups receiving the release immediately (matching STATION_GROUP_PATTERN)"
        ),
        json_schema_extra={"uniqueItems": True},
    )
    percent: StrictInt = Field(
        ge=0,
        le=100,
        description="Percentage (0 to 100) of all other stations admitted into the wave",
    )
    paused: StrictBool = Field(
        default=False,
        description="When true, stops every station (including listed groups) from taking the wave",
    )

    @model_validator(mode="after")
    def _validate_unique_groups(self) -> UpdateChannelRollout:
        if len(set(self.groups)) != len(self.groups):
            msg = "rollout.groups must not contain duplicate group names"
            raise ValueError(msg)
        return self


class UpdateChannelPayload(BaseModel):
    """Signed payload inside ``v1/<platform>/<channel>.json`` (ADR-0044 §6)."""

    contract_version: StrictInt = Field(
        default=1,
        ge=1,
        description=(
            "Major version of the update-channel contract (absent means 1). "
            "Readers refuse only a higher major version."
        ),
    )
    kind: Literal["silvasonic-update-channel"] = Field(
        description="Document type discriminator ('silvasonic-update-channel')",
    )
    platform: StrictStr = Field(
        min_length=3,
        max_length=64,
        pattern=SLOT_PLATFORM_PATTERN,
        description="Target hardware platform identifier (e.g. 'rpi5-arm64')",
    )
    channel: StrictStr = Field(
        pattern=UPDATE_CHANNEL_NAME_PATTERN,
        description="Channel name matching ^[a-z0-9-]{1,40}$ (e.g. 'beta', 'stable')",
    )
    sequence: StrictInt = Field(
        ge=1,
        le=MAX_CHANNEL_SEQUENCE,
        description="Strictly rising publication counter per channel (anti-replay, D4)",
    )
    published_at: AwareDatetime = Field(
        description="UTC RFC 3339 publication timestamp of this channel revision",
    )
    expires_at: AwareDatetime = Field(
        description="UTC RFC 3339 expiry timestamp strictly after published_at (D4)",
    )
    release: StrictStr = Field(
        pattern=SEMVER_PATTERN,
        description="Semantic version of the release offered by this channel",
    )
    schema_head: StrictInt = Field(
        ge=1,
        description="SQLite PRAGMA user_version schema head of the offered release",
    )
    bundle: UpdateChannelBundle = Field(
        description="Relative path, size, and SHA-256 of the signed slot bundle file",
    )
    rollout: UpdateChannelRollout = Field(
        description="Wave parameters (groups, percent, paused) evaluated locally by stations",
    )
    notes: (
        Annotated[
            dict[
                Annotated[StrictStr, Field(pattern=UPDATE_CHANNEL_NOTE_LANG_PATTERN)],
                Annotated[StrictStr, Field(min_length=1, max_length=MAX_CHANNEL_NOTE_LENGTH)],
            ],
            _NoteMapSchema,
        ]
        | None
    ) = Field(
        default=None,
        description="Optional short release notes keyed by language code (e.g. {'en': '...'})",
    )

    @field_validator("published_at", "expires_at", mode="before")
    @classmethod
    def _validate_timestamps(cls, value: Any) -> Any:
        return _reject_non_rfc3339_timestamp(value)

    @model_validator(mode="after")
    def _validate_expiry_after_publish(self) -> UpdateChannelPayload:
        if self.expires_at <= self.published_at:
            msg = "expires_at must be strictly after published_at"
            raise ValueError(msg)
        return self


class UpdateChannelEnvelope(BaseModel):
    """Single-file signed channel envelope stored at ``v1/<platform>/<channel>.json`` (D2)."""

    payload: StrictStr = Field(
        min_length=1,
        description="Standard base64 encoding of the exact signed UTF-8 payload bytes",
    )
    signature: StrictStr = Field(
        min_length=1,
        description="Standard base64 encoding of the detached DER CMS signature over payload bytes",
    )


def rollout_bucket(station_id: str | UUID, release: str) -> int:
    r"""Compute the deterministic wave bucket ``0..99`` for ``(station_id, release)`` (D5).

    Uses the first 8 bytes of ``SHA-256(UTF-8("<canonical_uuid>\n<release>"))``,
    interpreted as an unsigned big-endian integer modulo 100.
    """
    if isinstance(station_id, UUID):
        canonical_id = str(station_id)
    elif isinstance(station_id, str):
        canonical_id = str(UUID(station_id))
    else:
        msg = f"station_id must be a UUID or UUID string, got {type(station_id).__name__}"
        raise TypeError(msg)
    if not isinstance(release, str) or not release or "\n" in release or "\r" in release:
        msg = f"release must be a non-empty single-line string, got {release!r}"
        raise ValueError(msg)

    digest = hashlib.sha256(f"{canonical_id}\n{release}".encode()).digest()
    return int.from_bytes(digest[:8], "big") % 100


def station_in_wave(
    station_id: str | UUID,
    release: str,
    rollout: UpdateChannelRollout,
    *,
    station_group: str | None = None,
) -> bool:
    """Return whether a station qualifies for the update wave (ADR-0044 §6, D5).

    Pure function:
    - ``paused: true`` stops every station, including listed groups.
    - Otherwise a station qualifies if ``station_group`` is in ``rollout.groups``,
      or if ``rollout_bucket(station_id, release) < rollout.percent``.
    """
    if rollout.paused:
        return False
    if station_group is not None and station_group in rollout.groups:
        return True
    return rollout_bucket(station_id, release) < rollout.percent
