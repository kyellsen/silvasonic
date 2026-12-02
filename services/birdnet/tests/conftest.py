"""Shared fixtures for all BirdNET tests."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from silvasonic.birdnet.wiki_enricher import WikiEnrichmentResult


@pytest.fixture(autouse=True)
def enrichment_io() -> Iterator[SimpleNamespace]:
    """The background enrichment task reaches neither database nor network.

    Every test that runs the worker's loop starts the real task; only its two
    ways out are faked: ``seed`` (the read of the ``species`` table) finds
    nothing, ``lookup`` (``enrich_if_needed``) settles every label at once.
    A test changes ``side_effect`` / ``return_value`` to script them, or
    patches the real functions back in to test the lookup itself.
    """
    with (
        patch(
            "silvasonic.birdnet.enrichment_task.labels_to_enrich",
            new=AsyncMock(return_value=[]),
        ) as seed,
        patch(
            "silvasonic.birdnet.enrichment_task.enrich_if_needed",
            new=AsyncMock(return_value=WikiEnrichmentResult(settled=True)),
        ) as lookup,
    ):
        yield SimpleNamespace(seed=seed, lookup=lookup)
