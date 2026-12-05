"""Register the models whose output the station stores (ADR-0046).

A detection names the model that produced it by ``detections.model_id``.
The row behind that id holds the model's name, its version, the SHA-256 of
its weights and its licence.  An analyzer registers every model it runs once
at start, before it writes a detection: :func:`register_analysis_model`.

A row is written once and never changed by an analyzer.  If the row a
station holds says something else than the analyzer's own description of the
model, the analyzer must not run: its results would be filed under a
description that does not fit them.  A release that corrects a description
ships a migration that updates the row (ADR-0039).
"""

from typing import Any

from silvasonic.core.database.models.analysis import AnalysisModel
from silvasonic.core.schemas.analysis_models import AnalysisModelInfo
from sqlalchemy import or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession


class AnalysisModelConflictError(RuntimeError):
    """The database describes a model differently than the analyzer does."""


def model_row(info: AnalysisModelInfo) -> dict[str, Any]:
    """The ``analysis_models`` row of a model, without ``created_at``."""
    return {
        "id": info.id,
        "analyzer": info.analyzer,
        "name": info.name,
        "version": info.version,
        "weights_sha256": info.weights_sha256,
        "license": info.license,
        "label_set": info.label_set,
        "source_url": info.source_url,
        "files": [file.model_dump() for file in info.files],
    }


async def register_analysis_model(session: AsyncSession, info: AnalysisModelInfo) -> str:
    """Make sure the model has its row and return the row's id.

    The row is inserted if neither the id nor the weights are known.  The
    caller commits.

    Args:
        session: A session inside its (short) write transaction.
        info: The analyzer's description of the model.

    Returns:
        The ``analysis_models.id`` to store with each detection.

    Raises:
        AnalysisModelConflictError: If the database holds a row with this id
            or these weights that differs from ``info`` in any column.
    """
    expected = model_row(info)
    await session.execute(insert(AnalysisModel).values(expected).on_conflict_do_nothing())
    rows = (
        await session.execute(
            select(AnalysisModel).where(
                or_(
                    AnalysisModel.id == info.id,
                    AnalysisModel.weights_sha256 == info.weights_sha256,
                )
            )
        )
    ).scalars()
    for row in rows:
        differing = sorted(name for name, value in expected.items() if getattr(row, name) != value)
        if differing:
            msg = (
                f"analysis model {info.id!r} is recorded as {row.id!r} with a different "
                f"{', '.join(differing)}; the stored row is never overwritten"
            )
            raise AnalysisModelConflictError(msg)
    return info.id
