"""Shared fixtures for all BirdNET tests."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from silvasonic.birdnet.labels import LabelTable
from silvasonic.core.enrichment.wiki_enricher import WikiEnrichmentResult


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
            "silvasonic.core.enrichment.enrichment_task.labels_to_enrich",
            new=AsyncMock(return_value=[]),
        ) as seed,
        patch(
            "silvasonic.core.enrichment.enrichment_task.enrich_if_needed",
            new=AsyncMock(return_value=WikiEnrichmentResult(settled=True)),
        ) as lookup,
    ):
        yield SimpleNamespace(seed=seed, lookup=lookup)


@pytest.fixture(autouse=True)
def model_files() -> Iterator[MagicMock]:
    """No test has the model files: the check of their pins passes unseen.

    ``tests/unit/test_models.py`` tests the check itself, on files of its own.
    """
    with patch("silvasonic.birdnet.service.verify_files") as verify:
        yield verify


@pytest.fixture(autouse=True)
def model_runtime() -> Iterator[SimpleNamespace]:
    """No test loads a model: the engine is a mock and the label table empty.

    ``load_engine`` returns a ``MagicMock``; a test that scripts the scores
    sets ``return_value`` to an engine of its own, e.g. a ``LiteRtEngine``
    around a fake interpreter.  ``read_label_table`` returns a table with no
    classes.  ``tests/unit/test_engine.py`` and ``test_labels.py`` test the
    real functions.
    """
    empty = LabelTable(labels=(), geo_index=np.array([], dtype=np.int64))
    with (
        patch("silvasonic.birdnet.service.load_engine") as load_engine,
        patch("silvasonic.birdnet.service.read_label_table", return_value=empty) as read_table,
    ):
        yield SimpleNamespace(load_engine=load_engine, read_label_table=read_table)
