"""A stand-in analysis model for tests that store detections (ADR-0046).

Every detection and every rollup row names a row of ``analysis_models``.
A test that is not about models takes this one: ``TEST_MODEL_ID`` for the
``model_id`` column, :func:`add_test_model` to put the row there first.
"""

import hashlib

from silvasonic.core.database.analysis_models import register_analysis_model
from silvasonic.core.schemas.analysis_models import AnalysisModelInfo, ModelFile
from sqlalchemy.ext.asyncio import AsyncSession

TEST_LABEL_SET = "test-labels-1"

TEST_MODEL = AnalysisModelInfo(
    analyzer="birdnet",
    name="Test Model",
    version="1.0",
    weights_sha256="0123456789abcdef" * 4,
    license="CC0-1.0",
    label_set=TEST_LABEL_SET,
    source_url="https://example.org/test-model",
    files=[
        ModelFile(role="weights", name="test.onnx", sha256="0123456789abcdef" * 4, size_bytes=1024),
        ModelFile(role="labels", name="labels.csv", sha256="fedcba9876543210" * 4, size_bytes=64),
    ],
)

#: ``test-model-1-0-01234567``
TEST_MODEL_ID = TEST_MODEL.id


def other_test_model(version: str = "2.0") -> AnalysisModelInfo:
    """A second model: another version with other weights, for tests that need two."""
    digest = hashlib.sha256(version.encode()).hexdigest()
    return TEST_MODEL.model_copy(
        update={
            "version": version,
            "weights_sha256": digest,
            "files": [
                ModelFile(role="weights", name="test.onnx", sha256=digest, size_bytes=2048),
            ],
        }
    )


async def add_test_model(session: AsyncSession, info: AnalysisModelInfo = TEST_MODEL) -> str:
    """Put the model's row into the database of ``session``; the caller commits."""
    return await register_analysis_model(session, info)
