"""Identifiers of rows created at runtime (ADR-0033, ADR-0037).

A UUIDv7 is unique without a central authority and sorts by creation time.
The station database is SQLite, which cannot generate one, so the
application does, with the standard library's ``uuid.uuid7``.
"""

import uuid


def uuid7() -> uuid.UUID:
    """Return a new RFC 9562 UUIDv7."""
    return uuid.uuid7()
