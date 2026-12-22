"""Schema for the station database migration journal (ADR-0056 §2.3, §2.4).

``<data_root>/database/migration-journal.json`` lives beside the station SQLite
database and records every migration that has something to apply (``intent``
written durably before the migrating transaction commits, updated to
``applied`` after commit, optionally marked ``hold``) and every recovery
restore (``restore``, naming the migration entry it spent and the database file
it set aside).

Entries are numbered in writing order via strictly increasing positive integers
(``seq``).  "Newest" is always the highest ``seq``, never the latest timestamp,
because a Raspberry Pi without an RTC battery can write a later entry with an
earlier wall-clock time.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

#: Highest ``contract_version`` major version supported by this reader/writer.
MIGRATION_JOURNAL_CONTRACT_VERSION = 1

#: One safe bare POSIX filename inside the database directory without directory
#: separators or ``.`` / ``..`` traversal.  Uses ASCII character classes and no
#: lookarounds so Python, JSON Schema (ECMA-262), and Rust regex engines agree.
BARE_FILENAME_PATTERN = (
    r"^(?:[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*"
    r"|\.[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*"
    r"|\.\.[A-Za-z0-9._+@-]+)$"
)

#: State of a ``migration`` journal entry.
MigrationEntryState = Literal["intent", "applied"]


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


class MigrationJournalMigrationEntry(BaseModel):
    """One schema migration run that had pending files to apply (ADR-0056 §2.3)."""

    seq: StrictInt = Field(
        ge=1,
        description=(
            "Monotonically increasing entry number in writing order; "
            "'newest' is always the highest seq, never the latest timestamp"
        ),
    )
    kind: Literal["migration"] = Field(
        description="Discriminator identifying a schema migration entry",
    )
    state: MigrationEntryState = Field(
        description=(
            "Lifecycle state: 'intent' written durably before the migrating transaction "
            "commits, updated to 'applied' once committed"
        ),
    )
    from_version: StrictInt = Field(
        ge=1,
        description="SQLite PRAGMA user_version of the database before this migration",
    )
    to_version: StrictInt = Field(
        ge=2,
        description="Target SQLite PRAGMA user_version this migration advances to (> from_version)",
    )
    backup: StrictStr = Field(
        min_length=1,
        max_length=255,
        pattern=BARE_FILENAME_PATTERN,
        description="Bare filename of the pre-migration backup in the database directory",
    )
    release: StrictStr | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Optional release identifier that executed the migration step",
    )
    recorded_at: AwareDatetime = Field(
        description=(
            "UTC RFC 3339 timestamp recorded when the intent entry was written "
            "(informational only; never used for ordering)"
        ),
    )
    applied_at: AwareDatetime | None = Field(
        default=None,
        description=(
            "Optional UTC RFC 3339 timestamp recorded when state transitioned to 'applied'"
        ),
    )
    hold: StrictBool = Field(
        default=False,
        description=(
            "When true, the recover unit refuses to restore this entry's backup "
            "(TO-BE in P2: set by install.py rollback --keep-database)"
        ),
    )

    @field_validator("recorded_at", "applied_at", mode="before")
    @classmethod
    def _validate_timestamp_type(cls, value: Any) -> Any:
        return _reject_non_rfc3339_timestamp(value)

    @model_validator(mode="after")
    def _validate_versions(self) -> MigrationJournalMigrationEntry:
        if self.to_version <= self.from_version:
            msg = (
                f"migration entry seq={self.seq}: to_version ({self.to_version}) "
                f"must be greater than from_version ({self.from_version})"
            )
            raise ValueError(msg)
        return self


class MigrationJournalRestoreEntry(BaseModel):
    """One recovery restore performed by the recover unit (ADR-0056 §2.4)."""

    seq: StrictInt = Field(
        ge=1,
        description=(
            "Monotonically increasing entry number in writing order; "
            "'newest' is always the highest seq, never the latest timestamp"
        ),
    )
    kind: Literal["restore"] = Field(
        description="Discriminator identifying a database restore entry",
    )
    spends_seq: StrictInt = Field(
        ge=1,
        description=(
            "Entry number (seq) of the migration entry this restore spent; "
            "a spent migration entry is never selected as a recovery candidate again"
        ),
    )
    from_version: StrictInt = Field(
        ge=2,
        description="SQLite PRAGMA user_version of the newer database that was set aside",
    )
    to_version: StrictInt = Field(
        ge=1,
        description="SQLite PRAGMA user_version of the backup restored into place (< from_version)",
    )
    backup: StrictStr = Field(
        min_length=1,
        max_length=255,
        pattern=BARE_FILENAME_PATTERN,
        description="Bare filename of the backup copied into place in the database directory",
    )
    set_aside: StrictStr = Field(
        min_length=1,
        max_length=255,
        pattern=BARE_FILENAME_PATTERN,
        description=(
            "Bare filename of the displaced database file set aside in the database directory"
        ),
    )
    release: StrictStr | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Optional release identifier that executed the restore",
    )
    recorded_at: AwareDatetime = Field(
        description=(
            "UTC RFC 3339 timestamp recorded when the restore completed "
            "(informational only; never used for ordering)"
        ),
    )

    @field_validator("recorded_at", mode="before")
    @classmethod
    def _validate_timestamp_type(cls, value: Any) -> Any:
        return _reject_non_rfc3339_timestamp(value)

    @model_validator(mode="after")
    def _validate_restore_bounds(self) -> MigrationJournalRestoreEntry:
        if self.spends_seq >= self.seq:
            msg = (
                f"restore entry seq={self.seq}: spends_seq ({self.spends_seq}) "
                f"must be strictly less than seq ({self.seq})"
            )
            raise ValueError(msg)
        if self.to_version >= self.from_version:
            msg = (
                f"restore entry seq={self.seq}: to_version ({self.to_version}) "
                f"must be strictly less than from_version ({self.from_version})"
            )
            raise ValueError(msg)
        return self


MigrationJournalEntry = Annotated[
    MigrationJournalMigrationEntry | MigrationJournalRestoreEntry,
    Field(discriminator="kind"),
]


class MigrationJournal(BaseModel):
    """Top-level ``migration-journal.json`` document beside the station SQLite database."""

    contract_version: StrictInt = Field(
        default=1,
        ge=1,
        description=(
            "Major version of the migration-journal contract (absent means 1). "
            "Readers refuse only a higher major version."
        ),
    )
    entries: list[MigrationJournalEntry] = Field(
        default_factory=list,
        description=(
            "Ordered log of migration and restore entries with strictly increasing seq numbers"
        ),
    )

    @model_validator(mode="after")
    def _validate_entries_order_and_references(self) -> MigrationJournal:
        by_seq: dict[int, MigrationJournalEntry] = {}
        previous_seq = 0
        for entry in self.entries:
            if entry.seq <= previous_seq:
                msg = (
                    f"journal entries must have strictly increasing seq values "
                    f"(saw seq={entry.seq} after seq={previous_seq})"
                )
                raise ValueError(msg)
            if isinstance(entry, MigrationJournalRestoreEntry):
                spent = by_seq.get(entry.spends_seq)
                if spent is not None and not isinstance(spent, MigrationJournalMigrationEntry):
                    msg = (
                        f"restore entry seq={entry.seq}: spends_seq={entry.spends_seq} "
                        "must reference a migration entry"
                    )
                    raise ValueError(msg)
            by_seq[entry.seq] = entry
            previous_seq = entry.seq
        return self
