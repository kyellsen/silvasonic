#!/usr/bin/env python3
"""In-box SQLite continuity seeding and verification helper (R4f, M1).

Seeds deterministic rows across ``microphones``, ``analysis_models``,
``recordings`` (synced and unsynced), ``detections``, and ``settings`` into an
already-migrated station database, captures a canonical JSON snapshot of those
keyed rows, and verifies that every seeded row and value survives forward
migrations, database rollback, and subsequent re-migration intact.

Standard library only (runs cleanly under ``python3 -I -B``).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_MIC_ID = "01900000000070008000000000000001"
_MODEL_ID = "box-continuity-model-v1"
_REC_IDS = (
    "01900000000070008000000000000002",
    "01900000000070008000000000000003",
)
_DET_IDS = ("01900000000070008000000000000004",)
_SETTINGS_SECTIONS = ("box_continuity",)

_RECORDING_COLS = (
    "id",
    "started_at",
    "microphone_id",
    "raw_path",
    "duration_s",
    "sample_rate_hz",
    "channels",
    "raw_size_bytes",
    "processed_size_bytes",
    "clock_synced",
)
_DETECTION_COLS = (
    "id",
    "started_at",
    "ended_at",
    "recording_id",
    "analyzer",
    "model_id",
    "confidence",
    "label",
    "review_state",
)
_SETTINGS_COLS = ("section", "value", "revision")


def read_continuity_snapshot(db_path: Path) -> dict[str, dict[str, dict[str, Any]]]:
    """Read the seeded rows from ``recordings``, ``detections``, and ``settings``."""
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    try:
        rec_cols = ", ".join(_RECORDING_COLS)
        rec_ph = ", ".join("?" for _ in _REC_IDS)
        recordings = {
            str(row["id"]): {col: row[col] for col in _RECORDING_COLS}
            for row in con.execute(
                f"SELECT {rec_cols} FROM recordings WHERE id IN ({rec_ph}) ORDER BY id",
                _REC_IDS,
            )
        }

        det_cols = ", ".join(_DETECTION_COLS)
        det_ph = ", ".join("?" for _ in _DET_IDS)
        detections = {
            str(row["id"]): {col: row[col] for col in _DETECTION_COLS}
            for row in con.execute(
                f"SELECT {det_cols} FROM detections WHERE id IN ({det_ph}) ORDER BY id",
                _DET_IDS,
            )
        }

        set_cols = ", ".join(_SETTINGS_COLS)
        set_ph = ", ".join("?" for _ in _SETTINGS_SECTIONS)
        settings = {
            str(row["section"]): {col: row[col] for col in _SETTINGS_COLS}
            for row in con.execute(
                f"SELECT {set_cols} FROM settings WHERE section IN ({set_ph}) ORDER BY section",
                _SETTINGS_SECTIONS,
            )
        }
    finally:
        con.close()

    return {
        "recordings": recordings,
        "detections": detections,
        "settings": settings,
    }


def seed_continuity_data(db_path: Path) -> dict[str, dict[str, dict[str, Any]]]:
    """Insert deterministic rows into an existing migrated station DB and return their snapshot."""
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("PRAGMA foreign_keys = ON")
        con.execute(
            """
            INSERT OR IGNORE INTO microphones (
                id, hardware_id, name, serial_number, model, hardware
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                _MIC_ID,
                "usb-0869-0389-box1",
                "Box Continuity Mic",
                "00000000BOX1",
                "UltraMic 384K",
                '{"sample_rate_hz":384000}',
            ),
        )
        con.execute(
            """
            INSERT OR IGNORE INTO analysis_models (
                id, analyzer, name, version, weights_sha256, license, label_set
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _MODEL_ID,
                "birdnet",
                "box-birdnet",
                "1.0",
                "a" * 64,
                "MIT",
                "box-v1",
            ),
        )
        con.execute(
            """
            INSERT OR IGNORE INTO recordings (
                id, started_at, microphone_id, raw_path, duration_s,
                sample_rate_hz, channels, raw_size_bytes, processed_size_bytes, clock_synced
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _REC_IDS[0],
                1797854400000000,
                _MIC_ID,
                "2026-12-21T12-00-00Z_60s_a1b2c3d4_00000001.flac",
                60.0,
                48000,
                1,
                123456,
                0,
                1,
            ),
        )
        con.execute(
            """
            INSERT OR IGNORE INTO recordings (
                id, started_at, microphone_id, raw_path, duration_s,
                sample_rate_hz, channels, raw_size_bytes, processed_size_bytes, clock_synced
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _REC_IDS[1],
                1797854460000000,
                _MIC_ID,
                "2026-12-21T12-01-00Z_60s_a1b2c3d4_00000002_unsynced.flac",
                60.0,
                48000,
                1,
                123789,
                0,
                0,
            ),
        )
        con.execute(
            """
            INSERT OR IGNORE INTO detections (
                id, started_at, ended_at, recording_id, analyzer, model_id, confidence, label
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _DET_IDS[0],
                1797854403000000,
                1797854406000000,
                _REC_IDS[0],
                "birdnet",
                _MODEL_ID,
                0.91,
                "Turdus merula_Eurasian Blackbird",
            ),
        )
        con.execute(
            """
            INSERT OR IGNORE INTO settings (section, value, revision)
            VALUES (?, ?, ?)
            """,
            (
                _SETTINGS_SECTIONS[0],
                '{"marker":"preserved","n":42}',
                1,
            ),
        )
        con.commit()
    finally:
        con.close()
    return read_continuity_snapshot(db_path)


def assert_continuity_preserved(
    expected: Mapping[str, Any],
    actual: Mapping[str, Any],
) -> None:
    """Raise ``ValueError`` if any seeded row was lost or modified."""
    diffs: list[str] = []
    for table in ("recordings", "detections", "settings"):
        exp_rows = expected.get(table)
        act_rows = actual.get(table)
        if exp_rows != act_rows:
            diffs.append(f"{table}: expected={exp_rows!r}, actual={act_rows!r}")
    if diffs:
        raise ValueError("data continuity mismatch:\n" + "\n".join(diffs))


def main(argv: list[str] | None = None) -> int:
    """Seed, snapshot, or verify continuity rows in a station SQLite database."""
    parser = argparse.ArgumentParser(description="Station box DB continuity helper.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_seed = sub.add_parser("seed", help="Seed continuity rows and print JSON snapshot.")
    p_seed.add_argument("--database", type=Path, required=True)

    p_snap = sub.add_parser("snapshot", help="Print JSON snapshot of continuity rows.")
    p_snap.add_argument("--database", type=Path, required=True)

    p_ver = sub.add_parser("verify", help="Verify DB matches expected JSON snapshot.")
    p_ver.add_argument("--database", type=Path, required=True)
    p_ver.add_argument("--expected", type=Path, required=True)

    args = parser.parse_args(argv)
    if args.command == "seed":
        print(json.dumps(seed_continuity_data(args.database), sort_keys=True))
        return 0
    if args.command == "snapshot":
        print(json.dumps(read_continuity_snapshot(args.database), sort_keys=True))
        return 0
    if args.command == "verify":
        expected = json.loads(args.expected.read_text(encoding="utf-8"))
        actual = read_continuity_snapshot(args.database)
        try:
            assert_continuity_preserved(expected, actual)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps({"ok": True}))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
