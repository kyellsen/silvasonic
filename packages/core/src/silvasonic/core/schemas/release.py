"""Schema for a CI-built station release manifest (ADR-0042, B-8).

Each release unpacked into ``/opt/silvasonic/releases/<version>+<sha>/`` carries
a ``manifest.json`` file at the release root validated against
:class:`ReleaseManifest`.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, Field

from .analysis_models import SHA256_PATTERN

#: Target Linux CPU architectures for station release bundles (ADR-0049).
TargetArch = Literal["aarch64", "x86_64"]

#: Category of an artefact inside a release bundle.
ArtifactKind = Literal[
    "binary",
    "python_env",
    "web_bundle",
    "systemd_unit",
    "udev_rule",
    "tmpfiles_conf",
    "migration",
    "config",
    "contract",
    "other",
]

#: SemVer 2.0.0 building blocks (ASCII [0-9], no lookarounds for Python/Rust/ECMA-262 parity).
_SEMVER_NUMERIC = r"(?:0|[1-9][0-9]*)"
_SEMVER_PRERELEASE_ID = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_SEMVER_BUILD_ID = r"[0-9A-Za-z-]+"

#: Strict SemVer 2.0.0 without '+build' metadata for ReleaseManifest.version (B-5a, B-8).
RELEASE_VERSION_PATTERN = (
    rf"^{_SEMVER_NUMERIC}\.{_SEMVER_NUMERIC}\.{_SEMVER_NUMERIC}"
    rf"(?:-{_SEMVER_PRERELEASE_ID}(?:\.{_SEMVER_PRERELEASE_ID})*)?$"
)

#: Strict SemVer 2.0.0 string (MAJOR.MINOR.PATCH with optional pre-release/build metadata).
SEMVER_PATTERN = (
    rf"^{_SEMVER_NUMERIC}\.{_SEMVER_NUMERIC}\.{_SEMVER_NUMERIC}"
    rf"(?:-{_SEMVER_PRERELEASE_ID}(?:\.{_SEMVER_PRERELEASE_ID})*)?"
    rf"(?:\+{_SEMVER_BUILD_ID}(?:\.{_SEMVER_BUILD_ID})*)?$"
)

#: Full 40-character lowercase Git commit SHA-1.
COMMIT_SHA_PATTERN = r"^[0-9a-f]{40}$"

#: One safe POSIX path segment allowing '+' and dot-prefixed names while blocking '.' and '..'.
_PATH_SEGMENT = (
    r"(?:[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*"
    r"|\.[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*"
    r"|\.\.[A-Za-z0-9._+@-]+)"
)

#: Safe relative POSIX path without leading slash, empty segments, or '.' / '..' traversal.
#: Avoids lookarounds so both Python/JSON Schema and Rust regex engines accept it.
RELATIVE_PATH_PATTERN = f"^{_PATH_SEGMENT}(?:/{_PATH_SEGMENT})*$"


class ReleaseArtifact(BaseModel):
    """One file included in ``/opt/silvasonic/releases/<version>+<sha>/``."""

    path: str = Field(
        min_length=1,
        max_length=512,
        pattern=RELATIVE_PATH_PATTERN,
        description="Relative POSIX path inside the release directory",
    )
    kind: ArtifactKind = Field(description="Artefact role used during station installation")
    size_bytes: int = Field(ge=0, description="Exact file size in bytes")
    sha256: str = Field(
        pattern=SHA256_PATTERN,
        description="SHA-256 hex digest (64 lowercase hex digits)",
    )
    executable: bool = Field(
        default=False,
        description="Whether the installed file requires executable permissions",
    )


class ModelAsset(BaseModel):
    """A pinned ML model asset fetched into ``<data_root>/models/`` at install time."""

    id: str = Field(min_length=1, max_length=128, description="Stable model asset identifier")
    path: str = Field(
        min_length=1,
        max_length=512,
        pattern=RELATIVE_PATH_PATTERN,
        description="Target path relative to <data_root>/models/",
    )
    source_url: str = Field(
        pattern=r"^https://[!-~]+$",
        description=(
            "Pinned HTTPS URL fetched during station installation "
            "(printable ASCII without whitespace or newlines)"
        ),
    )
    size_bytes: int = Field(ge=1, description="Expected downloaded file size in bytes")
    sha256: str = Field(
        pattern=SHA256_PATTERN,
        description="Expected SHA-256 hex digest (64 lowercase hex digits)",
    )
    license: str = Field(
        min_length=1,
        description="SPDX licence identifier of the model asset (ADR-0046)",
    )


class ReleaseManifest(BaseModel):
    """Release metadata and checksum inventory for one tested station commit (``manifest.json``)."""

    contract_version: int = Field(
        default=1,
        ge=1,
        description=(
            "Major version of the release-manifest contract (absent means 1). "
            "Readers refuse only a higher major version."
        ),
    )
    version: str = Field(
        pattern=RELEASE_VERSION_PATTERN,
        description=(
            "Semantic version of this release bundle without '+build' metadata (e.g. '0.13.0', "
            "'0.13.0-rc.1'); combined with commit[:8] as '<version>+<short_sha>' for the "
            "release directory name and SILVASONIC_RELEASE_VERSION (B-5a, B-8)"
        ),
    )
    commit: str = Field(
        pattern=COMMIT_SHA_PATTERN,
        description="Full 40-character lowercase Git commit SHA built by CI",
    )
    built_at: AwareDatetime = Field(
        description="UTC RFC 3339 build timestamp recorded by CI",
    )
    target_arch: TargetArch = Field(
        description="Target Linux CPU architecture ('aarch64' or 'x86_64')",
    )
    target_os: str = Field(
        default="debian-13",
        min_length=1,
        description="Build and runtime OS baseline (e.g. 'debian-13')",
    )
    min_schema_version: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Optional minimum SQLite PRAGMA user_version required by this release (ADR-0039); "
            "omitted or null for releases that ship no database-accessing services (e.g. Stage 1)"
        ),
    )
    contracts: dict[str, Annotated[str, Field(pattern=SEMVER_PATTERN)]] = Field(
        min_length=1,
        description="Map of contract name to semantic version supported by this release",
    )
    artifacts: list[ReleaseArtifact] = Field(
        min_length=1,
        description="Every artefact included in the release bundle with size and SHA-256",
    )
    models: list[ModelAsset] = Field(
        default_factory=list,
        description="Pinned ML model assets fetched and verified into <data_root>/models/",
    )
