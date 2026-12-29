"""Integration tests: Station API on a v8 -> v9 migrated database (R4, R7).

Builds a real schema version 8 database holding pre-0009 BirdNET rows (a bat
stored as ``mammal``, *Homo sapiens* stored as ``species``), upgrades it with
the real migration runner to schema version 9, and exercises the Station API
against the migrated database:

*   ``/stats/categories`` places BirdNET's bat in ``bat`` and ``human`` as
    ``sound_class``;
*   species counts in ``/stats/summary`` and ``/stats/detections/timeline`` no
    longer count *Homo sapiens*;
*   ``GET /detections?category=bat`` returns detections from both ``birdnet``
    and ``bats``, and ``analyzer=`` separates them;
*   ``GET /detections/export`` (CSV and NDJSON) agrees on ``analyzer``,
    ``category``, ``validation``, and localized German ``common_name``
    (``"Mensch"`` and ``"Sirene"``).
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from silvasonic.api.app import create_app
from silvasonic.api.settings import ApiSettings
from silvasonic.core.database import migrate as migration_runner
from silvasonic.core.database.schema import SCHEMA_VERSION, migrate, migrations
from silvasonic.core.database.session import create_station_engine
from silvasonic.test_utils.schema import connect
from sqlalchemy import event

from ._factories import StaticStatus

MIC_ID = "019ad5c0000070008000000000000001"
REC_ID = "019ad5c0000070008000000000000003"
BIRDNET_MODEL_ID = "birdnet-plus-global-12k-3-0-1486452f"
BATS_MODEL_ID = "bsg-bat-1-0-12345678"
HOUR_US = 1764590400000000  # 2025-12-01T12:00:00Z


def _seed_v8_database(db_path: Path, *, include_bats_worker: bool = True) -> None:
    """Create a schema v8 database with pre-0009 BirdNET bat and human rows."""
    connection = connect(db_path)
    try:
        migrate(connection, migrations()[:8])
        connection.execute(
            """
            INSERT INTO microphone_profiles (slug, name, description, config, built_in)
            VALUES (
                'ultra', 'Ultra', 'Ultrasonic profile',
                '{"audio": {"sample_rate_hz": 384000, "channels": 1}}', 1
            )
            """
        )
        connection.execute(
            """
            INSERT INTO microphones (
                id, hardware_id, name, serial_number, model, connection_state, enrollment_state,
                first_seen_at, last_seen_at, enabled, profile_slug, hardware, workspace_name
            ) VALUES (
                ?, '0869:0389-TEST001', 'Meadow', 'TEST001', 'UltraMic', 'connected', 'enrolled',
                ?, ?, 1, 'ultra', '{}', 'ultra-test001'
            )
            """,
            (MIC_ID, HOUR_US, HOUR_US),
        )
        connection.execute(
            """
            INSERT INTO analysis_models (
                id, analyzer, name, version, weights_sha256, license, label_set,
                source_url, files, created_at
            ) VALUES (
                ?, 'birdnet', 'BirdNET+ Global 12K', '3.0',
                '1486452fd754cbddca267f1ef6f15bd244178f117fd1461a4fbc0b14a8dca223',
                'Apache-2.0', 'birdnet-plus-3-0-global-12k',
                'https://doi.org/10.5281/zenodo.24362980', '[]', ?
            )
            """,
            (BIRDNET_MODEL_ID, HOUR_US),
        )
        if include_bats_worker:
            connection.execute(
                """
                INSERT INTO analysis_models (
                    id, analyzer, name, version, weights_sha256, license, label_set,
                    source_url, files, created_at
                ) VALUES (
                    ?, 'bats', 'BSG-BAT', '1.0',
                    '1234567812345678123456781234567812345678123456781234567812345678',
                    'MIT', 'bsg-bat-1', 'https://example.invalid/bats', '[]', ?
                )
                """,
                (BATS_MODEL_ID, HOUR_US),
            )
        connection.execute(
            """
            INSERT INTO recordings (
                id, started_at, microphone_id, raw_path, processed_path, duration_s,
                sample_rate_hz, channels, raw_size_bytes, processed_size_bytes,
                analysis_state, clock_synced, time_quality
            ) VALUES (
                ?, ?, ?, 'ultra-test001/data/raw/rec.flac', 'ultra-test001/data/processed/rec.flac',
                60.0, 384000, 1, 1024, 512, '{}', 1, 'synced'
            )
            """,
            (REC_ID, HOUR_US, MIC_ID),
        )

        species_rows = [
            (
                "turdus-merula",
                "birdnet",
                "birdnet-plus-3-0-global-12k",
                "Turdus merula_Common Blackbird",
                "Turdus merula",
                '{"en": "Common Blackbird", "de": "Amsel"}',
                "bird",
                "species",
            ),
            # Pre-0009 bug: BirdNET bat stored as mammal.
            (
                "myotis-myotis",
                "birdnet",
                "birdnet-plus-3-0-global-12k",
                "Myotis myotis_Greater Mouse-eared Bat",
                "Myotis myotis",
                '{"en": "Greater Mouse-eared Bat", "de": "Großes Mausohr"}',
                "mammal",
                "species",
            ),
            (
                "vulpes-vulpes",
                "birdnet",
                "birdnet-plus-3-0-global-12k",
                "Vulpes vulpes_Red Fox",
                "Vulpes vulpes",
                '{"en": "Red Fox", "de": "Rotfuchs"}',
                "mammal",
                "species",
            ),
            # Pre-0009 bug: Homo sapiens stored as species under human.
            (
                "homo-sapiens",
                "birdnet",
                "birdnet-plus-3-0-global-12k",
                "Homo sapiens_Human",
                "Homo sapiens",
                '{"en": "Human", "de": "Mensch"}',
                "human",
                "species",
            ),
            (
                "siren",
                "birdnet",
                "birdnet-plus-3-0-global-12k",
                "Siren_Siren",
                "Siren",
                '{"en": "Siren", "de": "Sirene"}',
                "environment",
                "sound_class",
            ),
        ]
        if include_bats_worker:
            species_rows.append(
                (
                    "pipistrellus-pipistrellus",
                    "bats",
                    "bsg-bat-1",
                    "Pipistrellus pipistrellus",
                    "Pipistrellus pipistrellus",
                    '{"en": "Common Pipistrelle", "de": "Zwergfledermaus"}',
                    "bat",
                    "species",
                )
            )
        connection.executemany(
            """
            INSERT INTO species (
                id, analyzer, label_set, label, scientific_name, common_names,
                descriptions, category, record_type
            ) VALUES (?, ?, ?, ?, ?, ?, '{}', ?, ?)
            """,
            species_rows,
        )

        detections = [
            (
                "019ad5c0000070008000000000000101",
                HOUR_US + 1_000_000,
                HOUR_US + 4_000_000,
                "birdnet",
                BIRDNET_MODEL_ID,
                0.85,
                "Turdus merula_Common Blackbird",
                "turdus-merula",
                8,
            ),
            (
                "019ad5c0000070008000000000000102",
                HOUR_US + 5_000_000,
                HOUR_US + 8_000_000,
                "birdnet",
                BIRDNET_MODEL_ID,
                0.76,
                "Myotis myotis_Greater Mouse-eared Bat",
                "myotis-myotis",
                7,
            ),
            (
                "019ad5c0000070008000000000000103",
                HOUR_US + 10_000_000,
                HOUR_US + 13_000_000,
                "birdnet",
                BIRDNET_MODEL_ID,
                0.72,
                "Vulpes vulpes_Red Fox",
                "vulpes-vulpes",
                7,
            ),
            (
                "019ad5c0000070008000000000000104",
                HOUR_US + 15_000_000,
                HOUR_US + 18_000_000,
                "birdnet",
                BIRDNET_MODEL_ID,
                0.88,
                "Homo sapiens_Human",
                "homo-sapiens",
                8,
            ),
            (
                "019ad5c0000070008000000000000105",
                HOUR_US + 20_000_000,
                HOUR_US + 23_000_000,
                "birdnet",
                BIRDNET_MODEL_ID,
                0.81,
                "Siren_Siren",
                "siren",
                8,
            ),
        ]
        if include_bats_worker:
            detections.append(
                (
                    "019ad5c0000070008000000000000106",
                    HOUR_US + 25_000_000,
                    HOUR_US + 26_000_000,
                    "bats",
                    BATS_MODEL_ID,
                    0.92,
                    "Pipistrellus pipistrellus",
                    "pipistrellus-pipistrellus",
                    9,
                )
            )

        for det_id, start_us, end_us, analyzer, model_id, conf, label, sp_id, band in detections:
            connection.execute(
                """
                INSERT INTO detections (
                    id, started_at, ended_at, recording_id, analyzer, model_id,
                    confidence, label, species_id, details
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')
                """,
                (det_id, start_us, end_us, REC_ID, analyzer, model_id, conf, label, sp_id),
            )
            connection.execute(
                """
                INSERT INTO detection_rollups (
                    hour_started_at, microphone_id, species_id, model_id,
                    clock_synced, confidence_band, detection_count
                ) VALUES (?, ?, ?, ?, 1, ?, 1)
                """,
                (HOUR_US, MIC_ID, sp_id, model_id, band),
            )
        connection.commit()
    finally:
        connection.close()


@asynccontextmanager
async def _api_on_migrated_db(
    tmp_path: Path, *, include_bats_worker: bool = True
) -> AsyncGenerator[httpx.AsyncClient]:
    db_path = tmp_path / "silvasonic.db"
    _seed_v8_database(db_path, include_bats_worker=include_bats_worker)
    result = migration_runner.run(db_path, lock_timeout_s=5)
    assert (result.before, result.after) == (8, SCHEMA_VERSION)

    workspace = tmp_path / "workspace"
    for name in ("recorder", "birdnet", "bats"):
        (workspace / name).mkdir(parents=True, exist_ok=True)

    reader = create_station_engine(db_path, read_only=True)
    settings = ApiSettings(
        API_STORAGE_PATH=tmp_path,
        API_RECORDINGS_PATH=workspace / "recorder",
        API_ANALYZER_WORKSPACES_PATH=workspace,
        API_ANALYSIS_REFRESH_S=0,
    )
    app = create_app(settings, engine=reader, status_source=StaticStatus(beats=[]))
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
            yield http
    finally:
        await reader.dispose()


@pytest.mark.integration
class TestApiAfterMigration0009:
    """Station API endpoints reflect the corrected bat and human rows after migration 0009."""

    async def test_categories_species_counts_filters_and_export(self, tmp_path: Path) -> None:
        async with _api_on_migrated_db(tmp_path, include_bats_worker=True) as client:
            # /stats/categories: BirdNET's bat is under 'bat', human is 'sound_class'.
            categories_resp = await client.get("/api/v1/stats/categories")
            assert categories_resp.status_code == 200, categories_resp.text
            by_cat = {item["category"]: item for item in categories_resp.json()["items"]}
            assert by_cat == {
                "bird": {
                    "category": "bird",
                    "record_type": "species",
                    "detection_count": 1,
                    "species_count": 1,
                    "validation": "benchmarked",
                },
                "bat": {
                    "category": "bat",
                    "record_type": "species",
                    "detection_count": 2,
                    "species_count": 2,
                    "validation": "unvalidated",
                },
                "mammal": {
                    "category": "mammal",
                    "record_type": "species",
                    "detection_count": 1,
                    "species_count": 1,
                    "validation": "unvalidated",
                },
                "human": {
                    "category": "human",
                    "record_type": "sound_class",
                    "detection_count": 1,
                    "species_count": 1,
                    "validation": "unvalidated",
                },
                "environment": {
                    "category": "environment",
                    "record_type": "sound_class",
                    "detection_count": 1,
                    "species_count": 1,
                    "validation": "unvalidated",
                },
            }

            # Species counts no longer count Homo sapiens (nor Siren).
            summary = (await client.get("/api/v1/stats/summary")).json()
            assert summary["detection_count"] == 6
            assert summary["species_count"] == 4
            assert summary["new_species_count"] == 4

            human_summary = (
                await client.get("/api/v1/stats/summary", params={"category": "human"})
            ).json()
            assert human_summary["detection_count"] == 1
            assert human_summary["species_count"] == 0
            assert human_summary["new_species_count"] == 0

            timeline = (
                await client.get(
                    "/api/v1/stats/detections/timeline",
                    params={"bucket": "day", "timezone": "UTC"},
                )
            ).json()
            assert len(timeline["items"]) == 1
            assert timeline["items"][0]["detection_count"] == 6
            assert timeline["items"][0]["species_count"] == 4

            # category=bat finds detections of both analyzers; analyzer= tells them apart.
            both_bats = (await client.get("/api/v1/detections", params={"category": "bat"})).json()[
                "items"
            ]
            assert {(d["species_id"], d["analyzer"]) for d in both_bats} == {
                ("myotis-myotis", "birdnet"),
                ("pipistrellus-pipistrellus", "bats"),
            }

            birdnet_bats = (
                await client.get(
                    "/api/v1/detections", params={"category": "bat", "analyzer": "birdnet"}
                )
            ).json()["items"]
            assert [(d["species_id"], d["analyzer"]) for d in birdnet_bats] == [
                ("myotis-myotis", "birdnet")
            ]

            bats_worker_bats = (
                await client.get(
                    "/api/v1/detections", params={"category": "bat", "analyzer": "bats"}
                )
            ).json()["items"]
            assert [(d["species_id"], d["analyzer"]) for d in bats_worker_bats] == [
                ("pipistrellus-pipistrellus", "bats")
            ]

            # CSV export columns agree on analyzer, category, validation and German common names.
            csv_resp = await client.get(
                "/api/v1/detections/export", params={"format": "csv", "lang": "de"}
            )
            assert csv_resp.status_code == 200, csv_resp.text
            csv_rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
            by_species_csv = {row["species_id"]: row for row in csv_rows}
            assert by_species_csv["myotis-myotis"]["analyzer"] == "birdnet"
            assert by_species_csv["myotis-myotis"]["category"] == "bat"
            assert by_species_csv["myotis-myotis"]["validation"] == "unvalidated"
            assert by_species_csv["myotis-myotis"]["common_name"] == "Großes Mausohr"
            assert by_species_csv["pipistrellus-pipistrellus"]["analyzer"] == "bats"
            assert by_species_csv["pipistrellus-pipistrellus"]["category"] == "bat"
            assert by_species_csv["pipistrellus-pipistrellus"]["validation"] == "unvalidated"
            assert by_species_csv["homo-sapiens"]["category"] == "human"
            assert by_species_csv["homo-sapiens"]["validation"] == "unvalidated"
            assert by_species_csv["homo-sapiens"]["common_name"] == "Mensch"
            assert by_species_csv["siren"]["category"] == "environment"
            assert by_species_csv["siren"]["validation"] == "unvalidated"
            assert by_species_csv["siren"]["common_name"] == "Sirene"
            assert by_species_csv["turdus-merula"]["category"] == "bird"
            assert by_species_csv["turdus-merula"]["validation"] == "benchmarked"

            # NDJSON export filtered by category=bat agrees too.
            ndjson_resp = await client.get(
                "/api/v1/detections/export",
                params={"format": "ndjson", "category": "bat", "lang": "de"},
            )
            assert ndjson_resp.status_code == 200, ndjson_resp.text
            ndjson_rows = [json.loads(line) for line in ndjson_resp.text.splitlines() if line]
            assert {
                (r["species_id"], r["analyzer"], r["category"], r["validation"])
                for r in ndjson_rows
            } == {
                ("myotis-myotis", "birdnet", "bat", "unvalidated"),
                ("pipistrellus-pipistrellus", "bats", "bat", "unvalidated"),
            }

            # German Accept-Language on /detections and /species returns Mensch and Sirene (R7).
            de_detections = (
                await client.get("/api/v1/detections", headers={"Accept-Language": "de"})
            ).json()["items"]
            de_names = {d["species_id"]: d["common_name"] for d in de_detections}
            assert de_names["homo-sapiens"] == "Mensch"
            assert de_names["siren"] == "Sirene"

            human_page = (
                await client.get("/api/v1/species/homo-sapiens", headers={"Accept-Language": "de"})
            ).json()
            assert human_page["common_name"] == "Mensch"
            assert human_page["category"] == "human"

            siren_page = (
                await client.get("/api/v1/species/siren", headers={"Accept-Language": "de"})
            ).json()
            assert siren_page["common_name"] == "Sirene"
            assert siren_page["category"] == "environment"

    async def test_birdnet_only_bat_appears_in_categories_without_bats_worker(
        self, tmp_path: Path
    ) -> None:
        """A station running only BirdNET still shows 'bat' in /stats/categories."""
        async with _api_on_migrated_db(tmp_path, include_bats_worker=False) as client:
            categories = (await client.get("/api/v1/stats/categories")).json()["items"]
            by_cat = {item["category"]: item for item in categories}
            assert by_cat["bat"] == {
                "category": "bat",
                "record_type": "species",
                "detection_count": 1,
                "species_count": 1,
                "validation": "unvalidated",
            }
            bats = (await client.get("/api/v1/detections", params={"category": "bat"})).json()[
                "items"
            ]
            assert [(d["species_id"], d["analyzer"]) for d in bats] == [
                ("myotis-myotis", "birdnet")
            ]

    async def test_shared_bat_species_analyzer_filter_and_analyzers_list(
        self, tmp_path: Path
    ) -> None:
        """``/species`` filters and reports ``analyzers`` by who heard the animal, not row creator.

        Regression for Finding 1 (D5): *Vespertilio murinus* is registered by
        ``birdnet`` first (migrated from ``mammal`` to ``bat`` in 0009) and then
        also detected by ``bats``.  ``GET /species?category=bat&analyzer=bats``
        must include it with ``bats``'s own detection count, and
        ``GET /species/vespertilio-murinus`` must list both analyzers.
        """
        db_path = tmp_path / "silvasonic.db"
        _seed_v8_database(db_path, include_bats_worker=True)

        connection = connect(db_path)
        try:
            # BirdNET creates the Vespertilio murinus row (pre-0009: mammal).
            connection.execute(
                """
                INSERT INTO species (
                    id, analyzer, label_set, label, scientific_name, common_names,
                    descriptions, category, record_type
                ) VALUES (
                    'vespertilio-murinus', 'birdnet', 'birdnet-plus-3-0-global-12k',
                    'Vespertilio murinus_Parti-coloured Bat', 'Vespertilio murinus',
                    '{"en": "Parti-coloured Bat", "de": "Zweifarbfledermaus"}',
                    '{}', 'mammal', 'species'
                )
                """
            )
            # Never-detected species registered by bats to cover detected=false.
            connection.execute(
                """
                INSERT INTO species (
                    id, analyzer, label_set, label, scientific_name, common_names,
                    descriptions, category, record_type
                ) VALUES (
                    'nyctalus-leisleri', 'bats', 'bsg-bat-1',
                    'Nyctalus leisleri', 'Nyctalus leisleri',
                    '{"en": "Lesser Noctule"}',
                    '{}', 'bat', 'species'
                )
                """
            )
            # Both birdnet and bats detect Vespertilio murinus.
            connection.executemany(
                """
                INSERT INTO detections (
                    id, started_at, ended_at, recording_id, analyzer, model_id,
                    confidence, label, species_id, details
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')
                """,
                [
                    (
                        "019ad5c0000070008000000000000201",
                        HOUR_US + 30_000_000,
                        HOUR_US + 33_000_000,
                        REC_ID,
                        "birdnet",
                        BIRDNET_MODEL_ID,
                        0.79,
                        "Vespertilio murinus_Parti-coloured Bat",
                        "vespertilio-murinus",
                    ),
                    (
                        "019ad5c0000070008000000000000202",
                        HOUR_US + 40_000_000,
                        HOUR_US + 41_000_000,
                        REC_ID,
                        "bats",
                        BATS_MODEL_ID,
                        0.94,
                        "Vespertilio murinus",
                        "vespertilio-murinus",
                    ),
                ],
            )
            connection.commit()
        finally:
            connection.close()

        result = migration_runner.run(db_path, lock_timeout_s=5)
        assert (result.before, result.after) == (8, SCHEMA_VERSION)

        workspace = tmp_path / "workspace"
        for name in ("recorder", "birdnet", "bats"):
            (workspace / name).mkdir(parents=True, exist_ok=True)
        reader = create_station_engine(db_path, read_only=True)
        settings = ApiSettings(
            API_STORAGE_PATH=tmp_path,
            API_RECORDINGS_PATH=workspace / "recorder",
            API_ANALYZER_WORKSPACES_PATH=workspace,
            API_ANALYSIS_REFRESH_S=0,
        )
        app = create_app(settings, engine=reader, status_source=StaticStatus(beats=[]))
        transport = httpx.ASGITransport(app=app)
        try:
            async with httpx.AsyncClient(transport=transport, base_url="http://station") as client:
                det_bats = (
                    await client.get(
                        "/api/v1/detections", params={"category": "bat", "analyzer": "bats"}
                    )
                ).json()["items"]
                sp_bats = (
                    await client.get(
                        "/api/v1/species", params={"category": "bat", "analyzer": "bats"}
                    )
                ).json()["items"]
                assert {d["species_id"] for d in det_bats} == {
                    "pipistrellus-pipistrellus",
                    "vespertilio-murinus",
                }
                assert {s["id"] for s in sp_bats} == {
                    "pipistrellus-pipistrellus",
                    "vespertilio-murinus",
                }
                vesp_under_bats = next(s for s in sp_bats if s["id"] == "vespertilio-murinus")
                assert vesp_under_bats["stats"]["detection_count"] == 1
                assert vesp_under_bats["stats"]["max_confidence"] == 0.94
                assert vesp_under_bats["analyzers"] == ["bats", "birdnet"]

                sp_birdnet = (
                    await client.get(
                        "/api/v1/species", params={"category": "bat", "analyzer": "birdnet"}
                    )
                ).json()["items"]
                assert {s["id"] for s in sp_birdnet} == {"myotis-myotis", "vespertilio-murinus"}
                vesp_under_birdnet = next(s for s in sp_birdnet if s["id"] == "vespertilio-murinus")
                assert vesp_under_birdnet["stats"]["detection_count"] == 1
                assert vesp_under_birdnet["stats"]["max_confidence"] == 0.79
                assert vesp_under_birdnet["analyzers"] == ["bats", "birdnet"]

                portrait = (await client.get("/api/v1/species/vespertilio-murinus")).json()
                assert portrait["category"] == "bat"
                assert portrait["analyzers"] == ["bats", "birdnet"]
                assert portrait["stats"]["detection_count"] == 2

                # detected=false with analyzer=bats includes both bats-detected and
                # bats-registered species (never-detected nyctalus-leisleri).
                sp_bats_all = (
                    await client.get(
                        "/api/v1/species",
                        params={"category": "bat", "analyzer": "bats", "detected": "false"},
                    )
                ).json()["items"]
                assert {s["id"] for s in sp_bats_all} == {
                    "pipistrellus-pipistrellus",
                    "vespertilio-murinus",
                    "nyctalus-leisleri",
                }
        finally:
            await reader.dispose()

    async def test_species_request_reads_detections_at_most_twice(self, tmp_path: Path) -> None:
        """One ``/species`` or ``/species/{id}`` request reads ``detections`` in at most 2 queries.

        ``first_ever_detected_at`` and the species' ``analyzers`` list must be
        computed in a single per-page pass over ``ix_detections_species_id``
        instead of running a third query over the same detections.
        """
        db_path = tmp_path / "silvasonic.db"
        _seed_v8_database(db_path, include_bats_worker=True)
        result = migration_runner.run(db_path, lock_timeout_s=5)
        assert (result.before, result.after) == (8, SCHEMA_VERSION)

        workspace = tmp_path / "workspace"
        for name in ("recorder", "birdnet", "bats"):
            (workspace / name).mkdir(parents=True, exist_ok=True)

        reader = create_station_engine(db_path, read_only=True)
        statements: list[str] = []

        def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            statements.append(statement)

        event.listen(reader.sync_engine, "before_cursor_execute", record)
        settings = ApiSettings(
            API_STORAGE_PATH=tmp_path,
            API_RECORDINGS_PATH=workspace / "recorder",
            API_ANALYZER_WORKSPACES_PATH=workspace,
            API_ANALYSIS_REFRESH_S=0,
        )
        app = create_app(settings, engine=reader, status_source=StaticStatus(beats=[]))
        transport = httpx.ASGITransport(app=app)
        try:
            async with httpx.AsyncClient(transport=transport, base_url="http://station") as client:
                for path, params in [
                    ("/api/v1/species", {}),
                    ("/api/v1/species", {"analyzer": "birdnet"}),
                    ("/api/v1/species/myotis-myotis", {}),
                ]:
                    statements.clear()
                    resp = await client.get(path, params=params)
                    assert resp.status_code == 200, resp.text
                    detection_reads = [s for s in statements if "FROM detections" in s]
                    assert len(detection_reads) <= 2, (
                        f"{path} {params} read detections {len(detection_reads)} times: "
                        f"{detection_reads}"
                    )
        finally:
            await reader.dispose()
