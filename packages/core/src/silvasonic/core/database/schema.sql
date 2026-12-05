-- Silvasonic station schema (SQLite, ADR-0037), names per ADR-0033.
-- Schema version 4 (SCHEMA_VERSION in schema.py; raise both with every change).
--
-- Applied by silvasonic.core.database.schema when a connection finds
-- PRAGMA user_version = 0. The ORM models in silvasonic.core.database.models
-- mirror these tables.
--
-- Conventions:
--   * Every table is STRICT: SQLite rejects a value of the wrong type.
--   * An identifier of a row created at runtime is a UUIDv7, stored as 32
--     lower-case hex digits (SQLAlchemy's Uuid type on SQLite). The ORM
--     generates it (silvasonic.core.ids.uuid7); the column DEFAULT builds an
--     equivalent one (millisecond timestamp, version 7, variant 10xx, random
--     rest) for raw SQL that leaves it out.
--   * A point in time is INTEGER microseconds since the Unix epoch, UTC
--     (silvasonic.core.database.types.UTCDateTime).
--   * A boolean is INTEGER 0 or 1.
--   * A JSON document is TEXT that must be valid JSON.

CREATE TABLE microphone_profiles (
    slug TEXT NOT NULL PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    config TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(config)),
    built_in INTEGER NOT NULL DEFAULT 0 CHECK (built_in IN (0, 1))
) STRICT;

CREATE TABLE microphones (
    id TEXT NOT NULL PRIMARY KEY DEFAULT (lower(
        printf('%012x', CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER))
        || '7' || substr(hex(randomblob(2)), 2, 3)
        || substr('89ab', 1 + abs(random()) % 4, 1) || substr(hex(randomblob(2)), 2, 3)
        || hex(randomblob(6))
    )),
    hardware_id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    serial_number TEXT NOT NULL UNIQUE,
    model TEXT NOT NULL,
    connection_state TEXT NOT NULL DEFAULT 'disconnected',
    enrollment_state TEXT NOT NULL DEFAULT 'pending',
    first_seen_at INTEGER,
    last_seen_at INTEGER,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    profile_slug TEXT REFERENCES microphone_profiles (slug),
    hardware TEXT NOT NULL CHECK (json_valid(hardware)),
    workspace_name TEXT UNIQUE
) STRICT;

CREATE TABLE settings (
    section TEXT NOT NULL PRIMARY KEY,
    value TEXT NOT NULL CHECK (json_valid(value)),
    -- Optimistic concurrency for the API's If-Match (ADR-0033); every update bumps it
    revision INTEGER NOT NULL DEFAULT 1,
    updated_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER))
) STRICT;

CREATE TRIGGER settings_revision AFTER UPDATE ON settings
-- Every update ends at OLD + 1, also one that set revision itself (as in ADR-0033).
FOR EACH ROW WHEN NEW.revision IS NOT OLD.revision + 1
BEGIN
    UPDATE settings SET revision = OLD.revision + 1 WHERE section = NEW.section;
END;

CREATE TABLE modules (
    id TEXT NOT NULL PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    updated_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER))
) STRICT;

CREATE TABLE users (
    id TEXT NOT NULL PRIMARY KEY DEFAULT (lower(
        printf('%012x', CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER))
        || '7' || substr(hex(randomblob(2)), 2, 3)
        || substr('89ab', 1 + abs(random()) % 4, 1) || substr(hex(randomblob(2)), 2, 3)
        || hex(randomblob(6))
    )),
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER)),
    updated_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER))
) STRICT;

-- The models whose output decides what a detection says (ADR-0046): one row
-- per set of weights. The id is built from the model's name, its version and
-- its weights (silvasonic.core.schemas.analysis_models.analysis_model_id), so
-- the same file has the same id on every station.
CREATE TABLE analysis_models (
    id TEXT NOT NULL PRIMARY KEY,
    -- The module that runs the model: detections.analyzer
    analyzer TEXT NOT NULL,
    name TEXT NOT NULL,
    version TEXT NOT NULL,
    -- SHA-256 of the weights file, 64 lower-case hex digits
    weights_sha256 TEXT NOT NULL UNIQUE CHECK (
        length(weights_sha256) = 64 AND weights_sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    -- SPDX identifier of the licence the weights are published under
    license TEXT NOT NULL,
    -- The list of classes the model reports; species and rollups name it too
    label_set TEXT NOT NULL,
    source_url TEXT,
    -- Every file the results depend on: [{"role", "name", "sha256", "size_bytes"}]
    files TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(files)),
    -- When this station first ran the model
    created_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER))
) STRICT;

CREATE TABLE species (
    id TEXT NOT NULL PRIMARY KEY,
    analyzer TEXT NOT NULL,
    -- The label set whose class created the row: its names and category
    -- follow that set's taxonomy (analysis_models.label_set)
    label_set TEXT NOT NULL,
    label TEXT NOT NULL,
    scientific_name TEXT NOT NULL,
    common_names TEXT NOT NULL CHECK (json_valid(common_names)),
    -- Plain text by language; never HTML from outside
    descriptions TEXT NOT NULL CHECK (json_valid(descriptions)),
    -- Per language: {"url", "license", "license_url"} of the text in descriptions
    description_sources TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(description_sources)),
    category TEXT NOT NULL DEFAULT 'other',
    watched INTEGER NOT NULL DEFAULT 0 CHECK (watched IN (0, 1)),
    -- Picture in the BirdNET workspace and what its licence asks to show with it
    image_path TEXT,
    image_source TEXT,
    image_author TEXT,
    image_license TEXT,
    image_license_url TEXT,
    conservation_status TEXT,
    UNIQUE (label_set, label)
) STRICT;

CREATE TABLE weather_observations (
    observed_at INTEGER NOT NULL,
    source TEXT NOT NULL,
    station_code TEXT,
    temperature_c REAL,
    humidity_percent REAL,
    pressure_hpa REAL,
    wind_speed_kmh REAL,
    wind_gusts_kmh REAL,
    precipitation_mm REAL,
    cloud_cover_percent INTEGER,
    uv_index REAL,
    sunshine_duration_s REAL,
    weather_code INTEGER,
    forecast INTEGER NOT NULL DEFAULT 0 CHECK (forecast IN (0, 1)),
    extra TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(extra)),
    PRIMARY KEY (observed_at, source)
) STRICT;

CREATE TABLE recordings (
    id TEXT NOT NULL PRIMARY KEY DEFAULT (lower(
        printf('%012x', CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER))
        || '7' || substr(hex(randomblob(2)), 2, 3)
        || substr('89ab', 1 + abs(random()) % 4, 1) || substr(hex(randomblob(2)), 2, 3)
        || hex(randomblob(6))
    )),
    started_at INTEGER NOT NULL,
    microphone_id TEXT NOT NULL REFERENCES microphones (id),
    raw_path TEXT NOT NULL,
    processed_path TEXT,
    duration_s REAL NOT NULL,
    sample_rate_hz INTEGER NOT NULL,
    channels INTEGER NOT NULL DEFAULT 1,
    raw_size_bytes INTEGER NOT NULL,
    processed_size_bytes INTEGER NOT NULL DEFAULT 0,
    uploaded_at INTEGER,
    -- Soft delete: set when the local audio is removed (retention | missing)
    deleted_at INTEGER,
    deletion_reason TEXT,
    -- Worker Pull state per analyzer (ADR-0018, silvasonic.core.schemas.analysis)
    analysis_state TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(analysis_state)),
    -- 0: named while the system clock was unsynchronised (Issue 002)
    clock_synced INTEGER NOT NULL DEFAULT 1 CHECK (clock_synced IN (0, 1))
) STRICT;

CREATE INDEX ix_recordings_started_at ON recordings (started_at);
CREATE INDEX ix_recordings_microphone_id ON recordings (microphone_id);
-- One row per segment: both streams share the segment's name and the raw
-- stream is always recorded (ADR-0011), so the raw path names the segment.
CREATE UNIQUE INDEX ix_recordings_raw_path ON recordings (raw_path);
CREATE UNIQUE INDEX ix_recordings_processed_path ON recordings (processed_path);
-- Worker Pull: oldest recordings still on disk
CREATE INDEX ix_recordings_analysis_pending ON recordings (started_at) WHERE deleted_at IS NULL;
-- Upload Worker: oldest recordings not yet uploaded
CREATE INDEX ix_recordings_upload_pending ON recordings (started_at)
    WHERE uploaded_at IS NULL AND deleted_at IS NULL;

CREATE TABLE detections (
    id TEXT NOT NULL PRIMARY KEY DEFAULT (lower(
        printf('%012x', CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER))
        || '7' || substr(hex(randomblob(2)), 2, 3)
        || substr('89ab', 1 + abs(random()) % 4, 1) || substr(hex(randomblob(2)), 2, 3)
        || hex(randomblob(6))
    )),
    started_at INTEGER NOT NULL,
    ended_at INTEGER NOT NULL,
    recording_id TEXT NOT NULL REFERENCES recordings (id),
    analyzer TEXT NOT NULL,
    -- Which model produced the result: name, version, weights and licence
    model_id TEXT NOT NULL REFERENCES analysis_models (id),
    confidence REAL NOT NULL,
    label TEXT NOT NULL,
    species_id TEXT REFERENCES species (id),
    clip_path TEXT,
    details TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(details)),
    -- Review of the detection: unreviewed, confirmed, rejected
    review_state TEXT NOT NULL DEFAULT 'unreviewed',
    corrected_species_id TEXT REFERENCES species (id),
    review_note TEXT,
    reviewed_at INTEGER,
    reviewed_by TEXT REFERENCES users (id)
) STRICT;

CREATE INDEX ix_detections_started_at ON detections (started_at);
CREATE INDEX ix_detections_label ON detections (label);
CREATE INDEX ix_detections_species_id ON detections (species_id);
CREATE INDEX ix_detections_recording_id ON detections (recording_id);
CREATE INDEX ix_detections_analyzer ON detections (analyzer);

-- Detections per hour, microphone, species and model: the station's
-- long-term statistics (ADR-0037). Whoever inserts detections adds them here
-- in the same transaction (silvasonic.core.database.rollups). No row refers
-- to a detection or a recording, so the counts stay when old detections go.
-- The model is part of the key: counts of two models are never added up
-- unasked, and the model names the label set the species comes from.
-- The primary key is the table (WITHOUT ROWID): a time range reads it in order.
CREATE TABLE detection_rollups (
    -- Start of the UTC hour that holds the detections' started_at
    hour_started_at INTEGER NOT NULL CHECK (hour_started_at % 3600000000 = 0),
    microphone_id TEXT NOT NULL REFERENCES microphones (id),
    species_id TEXT NOT NULL REFERENCES species (id),
    model_id TEXT NOT NULL REFERENCES analysis_models (id),
    detection_count INTEGER NOT NULL CHECK (detection_count > 0),
    PRIMARY KEY (hour_started_at, microphone_id, species_id, model_id)
) STRICT, WITHOUT ROWID;

CREATE TABLE uploads (
    id TEXT NOT NULL PRIMARY KEY DEFAULT (lower(
        printf('%012x', CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER))
        || '7' || substr(hex(randomblob(2)), 2, 3)
        || substr('89ab', 1 + abs(random()) % 4, 1) || substr(hex(randomblob(2)), 2, 3)
        || hex(randomblob(6))
    )),
    recording_id TEXT NOT NULL REFERENCES recordings (id),
    attempted_at INTEGER NOT NULL,
    filename TEXT NOT NULL,
    remote_path TEXT,
    size_bytes INTEGER NOT NULL,
    success INTEGER NOT NULL CHECK (success IN (0, 1)),
    error_message TEXT
) STRICT;

CREATE INDEX ix_uploads_recording_id ON uploads (recording_id);
CREATE INDEX ix_uploads_attempted_at ON uploads (attempted_at DESC);
