"""Integration tests for the ``analysis_models`` table (ADR-0046).

Each test gets a database file of its own in ``tmp_path``.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from silvasonic.core.database.analysis_models import (
    AnalysisModelConflictError,
    model_row,
    register_analysis_model,
)
from silvasonic.core.database.models.analysis import AnalysisModel
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.schemas.analysis_models import AnalysisModelInfo
from silvasonic.test_utils.analysis_models import TEST_MODEL, TEST_MODEL_ID, other_test_model
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

type SessionFactory = async_sessionmaker[AsyncSession]


@pytest.fixture
async def session_factory(tmp_path: Path) -> AsyncIterator[SessionFactory]:
    """Sessions on a new station database file."""
    engine = create_station_engine(tmp_path / "silvasonic.db")
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


async def _register(session_factory: SessionFactory, info: AnalysisModelInfo) -> str:
    async with session_factory() as session:
        model_id = await register_analysis_model(session, info)
        await session.commit()
    return model_id


async def _rows(session_factory: SessionFactory) -> list[AnalysisModel]:
    async with session_factory() as session:
        return list(
            (await session.execute(select(AnalysisModel).order_by(AnalysisModel.id))).scalars()
        )


@pytest.mark.integration
class TestRegisterAnalysisModel:
    """A model is written once and never overwritten."""

    async def test_first_registration_writes_the_row(self, session_factory: SessionFactory) -> None:
        assert await _register(session_factory, TEST_MODEL) == TEST_MODEL_ID

        (row,) = await _rows(session_factory)
        assert row.id == TEST_MODEL_ID
        assert row.analyzer == TEST_MODEL.analyzer
        assert row.name == TEST_MODEL.name
        assert row.version == TEST_MODEL.version
        assert row.weights_sha256 == TEST_MODEL.weights_sha256
        assert row.license == TEST_MODEL.license
        assert row.label_set == TEST_MODEL.label_set
        assert row.source_url == TEST_MODEL.source_url
        assert row.files == [file.model_dump() for file in TEST_MODEL.files]
        assert row.created_at is not None

    async def test_second_registration_changes_nothing(
        self, session_factory: SessionFactory
    ) -> None:
        await _register(session_factory, TEST_MODEL)
        (first,) = await _rows(session_factory)

        assert await _register(session_factory, TEST_MODEL) == TEST_MODEL_ID

        (second,) = await _rows(session_factory)
        assert second.created_at == first.created_at

    async def test_two_models_have_two_rows(self, session_factory: SessionFactory) -> None:
        other = other_test_model()

        await _register(session_factory, TEST_MODEL)
        await _register(session_factory, other)

        assert {row.id for row in await _rows(session_factory)} == {TEST_MODEL_ID, other.id}

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("license", "CC-BY-NC-SA-4.0"),
            ("label_set", "another-label-set"),
            ("analyzer", "batdetect"),
            ("source_url", None),
            ("files", []),
        ],
    )
    async def test_differing_description_is_refused(
        self, session_factory: SessionFactory, field: str, value: object
    ) -> None:
        """Same id, another description: the stored row stays and the caller is told."""
        await _register(session_factory, TEST_MODEL)
        changed = TEST_MODEL.model_copy(update={field: value})

        with pytest.raises(AnalysisModelConflictError, match=field):
            await _register(session_factory, changed)

        (row,) = await _rows(session_factory)
        stored = model_row(TEST_MODEL)
        assert {name: getattr(row, name) for name in stored} == stored

    async def test_known_weights_under_another_name_are_refused(
        self, session_factory: SessionFactory
    ) -> None:
        """One set of weights has one row: a renamed model does not get a second."""
        await _register(session_factory, TEST_MODEL)
        renamed = TEST_MODEL.model_copy(update={"name": "Renamed Model"})
        assert renamed.id != TEST_MODEL_ID

        with pytest.raises(AnalysisModelConflictError, match=TEST_MODEL_ID):
            await _register(session_factory, renamed)

        assert [row.id for row in await _rows(session_factory)] == [TEST_MODEL_ID]


@pytest.mark.integration
class TestAnalysisModelsTable:
    """What the table itself refuses."""

    @pytest.mark.parametrize(
        "digest",
        [
            pytest.param("0123456789ABCDEF" * 4, id="upper-case"),
            pytest.param("0123456789abcdef" * 3, id="too-short"),
            pytest.param("0123456789abcdeg" * 4, id="not-hex"),
        ],
    )
    async def test_weights_must_be_a_lower_case_sha256(
        self, session_factory: SessionFactory, digest: str
    ) -> None:
        with pytest.raises(IntegrityError, match="CHECK constraint failed"):
            async with session_factory() as session:
                connection = await session.connection()
                await connection.exec_driver_sql(
                    "INSERT INTO analysis_models "
                    "(id, analyzer, name, version, weights_sha256, license, label_set) "
                    "VALUES ('m', 'birdnet', 'M', '1', ?, 'CC0-1.0', 'labels')",
                    (digest,),
                )

    async def test_files_must_be_json(self, session_factory: SessionFactory) -> None:
        with pytest.raises(IntegrityError, match="CHECK constraint failed"):
            async with session_factory() as session:
                connection = await session.connection()
                await connection.exec_driver_sql(
                    "INSERT INTO analysis_models "
                    "(id, analyzer, name, version, weights_sha256, license, label_set, files) "
                    "VALUES ('m', 'birdnet', 'M', '1', ?, 'CC0-1.0', 'labels', 'not json')",
                    ("0123456789abcdef" * 4,),
                )

    async def test_raw_insert_gets_timestamp_and_empty_file_list(
        self, session_factory: SessionFactory
    ) -> None:
        """The defaults of the table hold for a writer that is not the ORM."""
        async with session_factory() as session:
            connection = await session.connection()
            await connection.exec_driver_sql(
                "INSERT INTO analysis_models "
                "(id, analyzer, name, version, weights_sha256, license, label_set) "
                "VALUES ('m', 'birdnet', 'M', '1', ?, 'CC0-1.0', 'labels')",
                ("0123456789abcdef" * 4,),
            )
            await session.commit()

        (row,) = await _rows(session_factory)
        assert row.files == []
        assert row.created_at is not None
        async with session_factory() as session:
            count = (
                await session.execute(select(func.count()).select_from(AnalysisModel))
            ).scalar_one()
        assert count == 1
