"""BirdNET registers detected labels as species against a real database (ADR-0033).

A row is inserted once and then left as it is, except for common names in
languages it lacks: those are added when the model is loaded, so a station's
rows from before V2.4 had its names in 37 languages get them on the next
start of the worker.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from silvasonic.birdnet.species import (
    add_missing_common_names,
    common_names_to_add,
    ensure_species,
    v24_label,
    write_common_names,
)
from silvasonic.core.database.check import check_database_connection
from silvasonic.core.database.models.detections import Detection
from silvasonic.core.database.models.profiles import MicrophoneProfile
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.species import Species
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.session import get_read_session, get_session
from silvasonic.test_utils.analysis_models import add_test_model
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

BLACKBIRD = "Turdus merula_Eurasian Blackbird"
ROBIN = "Erithacus rubecula_European Robin"
NAMES = {"en": "Eurasian Blackbird", "de": "Amsel", "fr": "Merle noir"}
LABEL_SET = "birdnet-2-4"


@pytest.mark.integration
class TestEnsureSpecies:
    """First sighting inserts a minimal row; existing rows are never changed."""

    async def test_inserts_minimal_rows(self, station_db: Path) -> None:
        await check_database_connection()
        async with get_session() as session:
            await ensure_species(
                session,
                [
                    v24_label(BLACKBIRD),
                    v24_label("Dog_Dog"),
                    v24_label("Engine_Engine"),
                    v24_label("Gryllus assimilis_Gryllus assimilis"),
                    v24_label(BLACKBIRD),
                ],
                LABEL_SET,
            )
            await session.commit()

        async with get_session() as session:
            rows = {s.id: s for s in (await session.execute(select(Species))).scalars()}

        assert set(rows) == {"turdus-merula", "dog", "engine", "gryllus-assimilis"}
        bird = rows["turdus-merula"]
        assert bird.analyzer == "birdnet"
        assert bird.label_set == LABEL_SET
        assert bird.label == BLACKBIRD
        assert bird.scientific_name == "Turdus merula"
        assert bird.common_names == {"en": "Eurasian Blackbird"}
        assert bird.descriptions == {}
        assert bird.category == "bird"
        assert bird.watched is False
        # The taxon group, not the shape of the label (bug hunt X-09)
        assert rows["dog"].category == "mammal"
        assert rows["engine"].category == "environment"
        assert rows["gryllus-assimilis"].category == "insect"

    async def test_one_class_of_a_label_set_has_one_row(self, station_db: Path) -> None:
        """``(label_set, label)`` is unique: a second id for the same class is refused."""
        await check_database_connection()
        async with get_session() as session:
            await ensure_species(session, [v24_label(BLACKBIRD)], LABEL_SET)
            await session.commit()

        duplicate = Species(
            id="turdus-merula-again",
            analyzer="birdnet",
            label_set=LABEL_SET,
            label=BLACKBIRD,
            scientific_name="Turdus merula",
            common_names={},
            descriptions={},
        )
        with pytest.raises(IntegrityError, match="UNIQUE"):
            async with get_session() as session:
                session.add(duplicate)
                await session.commit()

        # The same label in another label set is another class
        async with get_session() as session:
            duplicate.label_set = "another-label-set"
            session.add(duplicate)
            await session.commit()

    async def test_keeps_curated_row(self, station_db: Path) -> None:
        await check_database_connection()
        async with get_session() as session:
            session.add(
                Species(
                    id="turdus-merula",
                    analyzer="birdnet",
                    label_set=LABEL_SET,
                    label=BLACKBIRD,
                    scientific_name="Turdus merula",
                    common_names={"en": "Blackbird", "de": "Amsel"},
                    descriptions={"de": "Häufiger Singvogel"},
                    category="bird",
                    watched=True,
                )
            )
            await session.commit()

        async with get_session() as session:
            await ensure_species(session, [v24_label(BLACKBIRD)], LABEL_SET)
            await session.commit()

        async with get_session() as session:
            row = await session.get(Species, "turdus-merula")

        assert row is not None
        assert row.common_names == {"en": "Blackbird", "de": "Amsel"}
        assert row.descriptions == {"de": "Häufiger Singvogel"}
        assert row.watched is True

    async def test_detection_references_species(self, station_db: Path) -> None:
        await check_database_connection()
        start = datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
        async with get_session() as session:
            session.add(MicrophoneProfile(slug="prof", name="prof", config={}))
            mic = Microphone(
                hardware_id="mic-s", name="m", serial_number="s", model="m", profile_slug="prof"
            )
            session.add(mic)
            await session.flush()
            rec = Recording(
                started_at=start,
                microphone_id=mic.id,
                raw_path="mic-s/raw.wav",
                duration_s=10.0,
                sample_rate_hz=48000,
                raw_size_bytes=100,
            )
            session.add(rec)
            await session.flush()

            await ensure_species(session, [v24_label(BLACKBIRD)], LABEL_SET)
            session.add(
                Detection(
                    started_at=start,
                    ended_at=start + timedelta(seconds=3),
                    recording_id=rec.id,
                    analyzer="birdnet",
                    model_id=await add_test_model(session),
                    confidence=0.9,
                    label=BLACKBIRD,
                    species_id="turdus-merula",
                    details={},
                )
            )
            await session.commit()

        async with get_session() as session:
            det = (await session.execute(select(Detection))).scalar_one()
            species = await session.get(Species, det.species_id)

        assert species is not None
        assert species.label == det.label
        assert det.review_state == "unreviewed"


@pytest.mark.integration
class TestMissingCommonNames:
    """A row gains the languages it lacks; nothing else of it changes."""

    async def _add(self, session_rows: list[Species]) -> None:
        await check_database_connection()
        async with get_session() as session:
            session.add_all(session_rows)
            await session.commit()

    async def _run(self) -> int:
        blackbird = replace(v24_label(BLACKBIRD), common_names=NAMES)
        robin = replace(
            v24_label(ROBIN),
            common_names={"en": "European Robin", "de": "Rotkehlchen"},
        )
        return await add_missing_common_names([blackbird, robin])

    async def test_a_station_row_from_before_gains_its_names(self, station_db: Path) -> None:
        await check_database_connection()
        async with get_session() as session:
            await ensure_species(session, [v24_label(BLACKBIRD)], LABEL_SET)
            await session.commit()

        assert await self._run() == 1

        async with get_session() as session:
            row = await session.get(Species, "turdus-merula")
        assert row is not None
        assert row.common_names == NAMES

    async def test_curated_names_and_the_rest_stay(self, station_db: Path) -> None:
        await self._add(
            [
                Species(
                    id="turdus-merula",
                    analyzer="birdnet",
                    label_set=LABEL_SET,
                    label=BLACKBIRD,
                    scientific_name="Turdus merula",
                    common_names={"en": "Blackbird", "de": "Schwarzdrossel"},
                    descriptions={"de": "Häufiger Singvogel"},
                    description_sources={"de": {"url": "https://de.wikipedia.org/wiki/Amsel"}},
                    category="bird",
                    watched=True,
                    image_path="wiki/img/turdus-merula.jpg",
                    image_author="Someone",
                    conservation_status="LC",
                )
            ]
        )

        assert await self._run() == 1

        async with get_session() as session:
            row = await session.get(Species, "turdus-merula")
        assert row is not None
        assert row.common_names == {"en": "Blackbird", "de": "Schwarzdrossel", "fr": "Merle noir"}
        assert row.descriptions == {"de": "Häufiger Singvogel"}
        assert row.description_sources == {"de": {"url": "https://de.wikipedia.org/wiki/Amsel"}}
        assert row.watched is True
        assert row.image_path == "wiki/img/turdus-merula.jpg"
        assert row.image_author == "Someone"
        assert row.conservation_status == "LC"

    async def test_a_second_load_writes_nothing(self, station_db: Path) -> None:
        await check_database_connection()
        async with get_session() as session:
            await ensure_species(session, [v24_label(BLACKBIRD), v24_label(ROBIN)], LABEL_SET)
            await session.commit()

        assert await self._run() == 2
        with patch("silvasonic.birdnet.species.get_session") as write:
            assert await self._run() == 0
        write.assert_not_called()  # no write transaction, so no write lock

    async def test_many_rows_in_short_write_transactions(self, station_db: Path) -> None:
        """Three hundred rows: two write transactions, none for the whole label set."""
        labels = [
            replace(
                v24_label(f"Genus species{i}_Bird {i}"),
                common_names={"en": f"Bird {i}", "de": f"Vogel {i}"},
            )
            for i in range(300)
        ]
        await check_database_connection()
        async with get_session() as session:
            await ensure_species(session, [v24_label(m.label) for m in labels], LABEL_SET)
            await session.commit()

        with patch("silvasonic.birdnet.species.get_session", wraps=get_session) as write:
            assert await add_missing_common_names(labels) == 300

        assert write.call_count == 2
        async with get_session() as session:
            names = (await session.execute(select(Species.common_names))).scalars().all()
        assert len(names) == 300
        assert all(set(n) == {"en", "de"} for n in names)

    async def test_a_name_written_after_the_read_wins(self, station_db: Path) -> None:
        """The write merges in SQL: a name stored since the read is never overwritten."""
        await check_database_connection()
        async with get_session() as session:
            await ensure_species(session, [v24_label(BLACKBIRD)], LABEL_SET)
            await session.commit()
        blackbird = replace(v24_label(BLACKBIRD), common_names=NAMES)

        async with get_read_session() as session:
            missing = await common_names_to_add(session, [blackbird])
        assert missing == {"turdus-merula": {"de": "Amsel", "fr": "Merle noir"}}
        async with get_session() as session:
            row = await session.get(Species, "turdus-merula")
            assert row is not None
            row.common_names = {**row.common_names, "de": "Schwarzdrossel"}
            await session.commit()
        async with get_session() as session:
            await write_common_names(session, missing)
            await session.commit()

        async with get_session() as session:
            row = await session.get(Species, "turdus-merula")
        assert row is not None
        assert row.common_names == {
            "en": "Eurasian Blackbird",
            "de": "Schwarzdrossel",
            "fr": "Merle noir",
        }

    async def test_a_row_of_another_label_set_gains_the_names(self, station_db: Path) -> None:
        """Matched by species: a V3.0 row gains V2.4's languages, and the other way round."""
        await self._add(
            [
                Species(
                    id="turdus-merula",
                    analyzer="birdnet",
                    label_set="birdnet-plus-3-0-global-10k",
                    label="Turdus merula_Common Blackbird",
                    scientific_name="Turdus merula",
                    common_names={"en": "Common Blackbird"},
                    descriptions={},
                )
            ]
        )

        assert await self._run() == 1

        async with get_session() as session:
            row = await session.get(Species, "turdus-merula")
        assert row is not None
        assert row.common_names == {"en": "Common Blackbird", "de": "Amsel", "fr": "Merle noir"}
        assert row.label_set == "birdnet-plus-3-0-global-10k", "the row keeps its origin"
        assert row.label == "Turdus merula_Common Blackbird"

    async def test_unknown_species_and_other_analyzers_stay(self, station_db: Path) -> None:
        await self._add(
            [
                Species(
                    id="gun",
                    analyzer="birdnet",
                    label_set=LABEL_SET,
                    label="Gun_Gun",
                    scientific_name="Gun",
                    common_names={"en": "Gun"},
                    descriptions={},
                ),
                Species(
                    id="erithacus-rubecula",
                    analyzer="bats",
                    label_set="bats-test",
                    label="Erithacus rubecula",
                    scientific_name="Erithacus rubecula",
                    common_names={"en": "Robin"},
                    descriptions={},
                ),
            ]
        )

        assert await self._run() == 0

        async with get_session() as session:
            rows = {
                s.id: s.common_names for s in (await session.execute(select(Species))).scalars()
            }
        assert rows == {"gun": {"en": "Gun"}, "erithacus-rubecula": {"en": "Robin"}}

    async def test_two_classes_of_one_species_the_first_names_count(self, station_db: Path) -> None:
        await check_database_connection()
        async with get_session() as session:
            await ensure_species(session, [v24_label(BLACKBIRD)], LABEL_SET)
            await session.commit()
        first = replace(v24_label(BLACKBIRD), common_names={"de": "Amsel"})
        second = replace(v24_label(BLACKBIRD), common_names={"de": "Schwarzdrossel", "fr": "Merle"})

        assert await add_missing_common_names([first, second]) == 1
        async with get_session() as session:
            row = await session.get(Species, "turdus-merula")

        assert row is not None
        assert row.common_names == {"en": "Eurasian Blackbird", "de": "Amsel"}
