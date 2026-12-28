"""BirdNET records the models it runs in ``analysis_models`` (ADR-0046)."""

from pathlib import Path

import pytest
from silvasonic.birdnet.models import BIRDNET_PLUS_V3_0_12K
from silvasonic.birdnet.service import register_models
from silvasonic.core.database.analysis_models import AnalysisModelConflictError, model_row
from silvasonic.core.database.check import check_database_connection
from silvasonic.core.database.models.analysis import AnalysisModel
from silvasonic.core.database.session import get_session
from sqlalchemy import select


async def _models() -> dict[str, AnalysisModel]:
    async with get_session() as session:
        rows = (await session.execute(select(AnalysisModel))).scalars()
        return {row.id: row for row in rows}


@pytest.mark.integration
class TestRegisterModels:
    """The acoustic model and its range model each get one row."""

    async def test_writes_both_models(self, station_db: Path) -> None:
        await check_database_connection()

        await register_models(BIRDNET_PLUS_V3_0_12K)

        models = await _models()
        assert set(models) == {
            BIRDNET_PLUS_V3_0_12K.acoustic.id,
            BIRDNET_PLUS_V3_0_12K.geo.id,
        }
        acoustic = models[BIRDNET_PLUS_V3_0_12K.acoustic.id]
        assert acoustic.analyzer == "birdnet"
        assert acoustic.name == "BirdNET+ Global 12K"
        assert acoustic.version == "3.0"
        assert acoustic.weights_sha256 == BIRDNET_PLUS_V3_0_12K.acoustic.weights.sha256
        assert acoustic.license == "Apache-2.0"
        assert acoustic.label_set == "birdnet-plus-3-0-global-12k"
        assert [file["role"] for file in acoustic.files] == ["weights", "labels", "license"]

    async def test_restart_changes_nothing(self, station_db: Path) -> None:
        """Every start registers again; the rows of the first start stay as they are."""
        await check_database_connection()
        await register_models(BIRDNET_PLUS_V3_0_12K)
        first = {model_id: row.created_at for model_id, row in (await _models()).items()}

        await register_models(BIRDNET_PLUS_V3_0_12K)

        second = {model_id: row.created_at for model_id, row in (await _models()).items()}
        assert second == first

    async def test_conflicting_row_stops_the_registration(self, station_db: Path) -> None:
        """A station whose row says another licence gets neither model written anew."""
        await check_database_connection()
        stored = {**model_row(BIRDNET_PLUS_V3_0_12K.acoustic.info), "license": "MIT"}
        async with get_session() as session:
            session.add(AnalysisModel(**stored))
            await session.commit()

        with pytest.raises(AnalysisModelConflictError, match="license"):
            await register_models(BIRDNET_PLUS_V3_0_12K)

        models = await _models()
        assert set(models) == {BIRDNET_PLUS_V3_0_12K.acoustic.id}
        assert models[BIRDNET_PLUS_V3_0_12K.acoustic.id].license == "MIT"
