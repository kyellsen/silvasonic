"""Unit tests: identifiers stay valid and ordered across generator changes.

Rows written before the services moved from the ``uuid6`` package to the
standard library's ``uuid.uuid7`` keep their keys.  They must still read as
RFC 9562 UUIDv7 in the form the station database stores (32 lower-case hex
digits, ``Uuid`` on SQLite), and a key made now must sort after them, as
UUID and as stored text.  The API breaks ties in its keyset pagination by
these keys.
"""

from __future__ import annotations

import itertools
import threading
import uuid

import pytest
from silvasonic.core.ids import uuid7
from sqlalchemy import Uuid
from sqlalchemy.dialects import sqlite

# Keys of recordings, detections and a microphone written by the stack of
# 2026-12-05 (Debian bookworm images, ``uuid6`` 2025.0.1), as stored.
STORED_BEFORE = (
    "01a247494d3a7758b5a514534efd3fce",
    "01a247494d407834b5a484c1cf898ff5",
    "01a2474d2dff7f469f1ca94fdfad4297",
    "01a2474d289772108ad0c2fd06b04132",
    "01a24748a3ed7e118048b9c8d01814e4",
)

_DIALECT = sqlite.dialect()


def _stored(value: uuid.UUID) -> str:
    bind = Uuid().bind_processor(_DIALECT)
    assert bind is not None
    return bind(value)


def _loaded(value: str) -> uuid.UUID:
    result = Uuid().result_processor(_DIALECT, None)
    assert result is not None
    return result(value)


@pytest.mark.unit
class TestStoredIdentifiers:
    """Keys from before the switch next to keys made now."""

    @pytest.mark.parametrize("stored", STORED_BEFORE)
    def test_stored_key_reads_as_uuidv7(self, stored: str) -> None:
        """The column type loads it as a version 7, RFC 9562 UUID that stores back unchanged."""
        value = _loaded(stored)
        assert value.version == 7
        assert value.variant == uuid.RFC_4122
        assert _stored(value) == stored

    def test_new_key_is_stored_in_the_same_form(self) -> None:
        """32 lower-case hex digits, like the stored ones."""
        stored = _stored(uuid7())
        assert len(stored) == 32
        assert stored == stored.lower()
        assert int(stored, 16) >= 0

    def test_new_key_sorts_after_stored_keys(self) -> None:
        """As UUID and as the text SQLite compares."""
        new = uuid7()
        assert all(new > _loaded(stored) for stored in STORED_BEFORE)
        assert _stored(new) > max(STORED_BEFORE)


@pytest.mark.unit
class TestGeneratorUnderLoad:
    """Many keys at once, as an Indexer catching up on a backlog makes them."""

    def test_burst_is_unique_and_ascending(self) -> None:
        """100 000 keys from one thread are distinct and in creation order."""
        keys = [uuid7() for _ in range(100_000)]
        assert all(a < b for a, b in itertools.pairwise(keys))

    def test_threads_never_share_a_key(self) -> None:
        """Eight threads making keys at the same time never collide."""
        results: list[list[uuid.UUID]] = [[] for _ in range(8)]

        def make(out: list[uuid.UUID]) -> None:
            out.extend(uuid7() for _ in range(25_000))

        threads = [threading.Thread(target=make, args=(out,)) for out in results]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        keys = [key for out in results for key in out]
        assert len(set(keys)) == len(keys) == 200_000
        assert all(key.version == 7 for key in keys)
