-- 0001_baseline: the station schema as v0.9.0 releases it (ADR-0039).
--
-- SQLite, names per ADR-0033. A new database is built from this file and
-- every file after it; an existing one has had it applied if its
-- PRAGMA user_version is 1 or more. Until the v0.9.0 tag this file still
-- changes; from the tag on it is frozen, and every change is a new file.
-- The ORM models in silvasonic.core.database.models mirror these tables.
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
--   * Every CHECK constraint has a name, <table>_<column>_<rule>: a violation
--     reports it, and a later migration can refer to it.
--   * A comment stands inside the statement it explains: SQLite stores a
--     statement from CREATE on, so only such a comment reaches schema.sql.

CREATE TABLE microphone_profiles (
    slug TEXT NOT NULL PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    config TEXT NOT NULL DEFAULT '{}'
        CONSTRAINT microphone_profiles_config_json CHECK (json_valid(config)),
    built_in INTEGER NOT NULL DEFAULT 0
        CONSTRAINT microphone_profiles_built_in_bool CHECK (built_in IN (0, 1))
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
    enabled INTEGER NOT NULL DEFAULT 1
        CONSTRAINT microphones_enabled_bool CHECK (enabled IN (0, 1)),
    profile_slug TEXT REFERENCES microphone_profiles (slug),
    hardware TEXT NOT NULL CONSTRAINT microphones_hardware_json CHECK (json_valid(hardware)),
    workspace_name TEXT UNIQUE
) STRICT;

CREATE TABLE settings (
    section TEXT NOT NULL PRIMARY KEY,
    value TEXT NOT NULL CONSTRAINT settings_value_json CHECK (json_valid(value)),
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
    enabled INTEGER NOT NULL DEFAULT 1 CONSTRAINT modules_enabled_bool CHECK (enabled IN (0, 1)),
    updated_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER))
) STRICT;

CREATE TABLE switches (
    -- Every state a microphone or a module was switched to, in the order the
    -- station wrote them: what coverage ("was it meant to record at t?") and
    -- overdue analysis ("since when is it on?") are computed from (views
    -- switch_intervals and switched_on). Only grows: the triggers below
    -- write it, two more refuse every UPDATE and DELETE. No reference to the
    -- row it describes, so the history outlives a deleted microphone.
    --
    -- The order of writing, also where the clock went back
    id INTEGER PRIMARY KEY,
    subject TEXT NOT NULL
        CONSTRAINT switches_subject_known CHECK (subject IN ('microphone', 'module')),
    -- microphones.id or modules.id
    subject_id TEXT NOT NULL,
    enabled INTEGER NOT NULL CONSTRAINT switches_enabled_bool CHECK (enabled IN (0, 1)),
    -- microphones.enrollment_state; NULL for a module
    enrollment_state TEXT,
    -- When the state was written, as the station's clock said: an unset
    -- clock gives a wrong time here as it does in recordings
    switched_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER)),
    -- 1: not seen when it happened but estimated, by a migration that starts
    -- the history of a row older than the history; 0 for what a trigger wrote
    estimated INTEGER NOT NULL DEFAULT 0
        CONSTRAINT switches_estimated_bool CHECK (estimated IN (0, 1)),
    CONSTRAINT switches_enrollment_state_microphone_only
        CHECK ((subject = 'microphone') = (enrollment_state IS NOT NULL))
) STRICT;

CREATE INDEX ix_switches_subject ON switches (subject, subject_id, id);

CREATE TRIGGER switches_never_updated BEFORE UPDATE ON switches
BEGIN
    SELECT RAISE(ABORT, 'switches only grows: a switch is never changed');
END;

CREATE TRIGGER switches_never_deleted BEFORE DELETE ON switches
BEGIN
    SELECT RAISE(ABORT, 'switches only grows: a switch is never deleted');
END;

CREATE TRIGGER microphones_switch_first AFTER INSERT ON microphones
-- A microphone's first state starts its history
BEGIN
    INSERT INTO switches (subject, subject_id, enabled, enrollment_state)
    VALUES ('microphone', NEW.id, NEW.enabled, NEW.enrollment_state);
END;

CREATE TRIGGER microphones_switch_changed AFTER UPDATE OF enabled, enrollment_state ON microphones
FOR EACH ROW
WHEN OLD.enabled IS NOT NEW.enabled OR OLD.enrollment_state IS NOT NEW.enrollment_state
BEGIN
    INSERT INTO switches (subject, subject_id, enabled, enrollment_state)
    VALUES ('microphone', NEW.id, NEW.enabled, NEW.enrollment_state);
END;

CREATE TRIGGER modules_switch_first AFTER INSERT ON modules
-- A module's first state starts its history
BEGIN
    INSERT INTO switches (subject, subject_id, enabled) VALUES ('module', NEW.id, NEW.enabled);
END;

CREATE TRIGGER modules_switch_changed AFTER UPDATE OF enabled ON modules
FOR EACH ROW WHEN OLD.enabled IS NOT NEW.enabled
BEGIN
    INSERT INTO switches (subject, subject_id, enabled) VALUES ('module', NEW.id, NEW.enabled);
END;

CREATE TABLE users (
    id TEXT NOT NULL PRIMARY KEY DEFAULT (lower(
        printf('%012x', CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER))
        || '7' || substr(hex(randomblob(2)), 2, 3)
        || substr('89ab', 1 + abs(random()) % 4, 1) || substr(hex(randomblob(2)), 2, 3)
        || hex(randomblob(6))
    )),
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1 CONSTRAINT users_active_bool CHECK (active IN (0, 1)),
    created_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER)),
    updated_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER))
) STRICT;

CREATE TABLE analysis_models (
    -- The models whose output decides what a detection says (ADR-0046): one
    -- row per set of weights. The id is built from the model's name, its
    -- version and its weights
    -- (silvasonic.core.schemas.analysis_models.analysis_model_id), so the
    -- same file has the same id on every station.
    id TEXT NOT NULL PRIMARY KEY,
    -- The module that runs the model: detections.analyzer
    analyzer TEXT NOT NULL,
    name TEXT NOT NULL,
    version TEXT NOT NULL,
    -- SHA-256 of the weights file, 64 lower-case hex digits
    weights_sha256 TEXT NOT NULL UNIQUE
        CONSTRAINT analysis_models_weights_sha256_hex CHECK (
            length(weights_sha256) = 64 AND weights_sha256 NOT GLOB '*[^0-9a-f]*'
        ),
    -- SPDX identifier of the licence the weights are published under
    license TEXT NOT NULL,
    -- The list of classes the model reports; species and rollups name it too
    label_set TEXT NOT NULL,
    source_url TEXT,
    -- Every file the results depend on: [{"role", "name", "sha256", "size_bytes"}]
    files TEXT NOT NULL DEFAULT '[]'
        CONSTRAINT analysis_models_files_json CHECK (json_valid(files)),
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
    common_names TEXT NOT NULL
        CONSTRAINT species_common_names_json CHECK (json_valid(common_names)),
    -- Plain text by language; never HTML from outside
    descriptions TEXT NOT NULL
        CONSTRAINT species_descriptions_json CHECK (json_valid(descriptions)),
    -- Per language: {"url", "license", "license_url"} of the text in descriptions
    description_sources TEXT NOT NULL DEFAULT '{}'
        CONSTRAINT species_description_sources_json CHECK (json_valid(description_sources)),
    category TEXT NOT NULL DEFAULT 'other',
    -- species: a taxon; sound_class: a class that is none, such as an engine
    -- or a human voice, which is not counted as a species. From the label
    -- set where it says so, else from the category
    -- (silvasonic.core.schemas.species.record_type_of)
    record_type TEXT NOT NULL DEFAULT 'species'
        CONSTRAINT species_record_type_known CHECK (record_type IN ('species', 'sound_class')),
    watched INTEGER NOT NULL DEFAULT 0 CONSTRAINT species_watched_bool CHECK (watched IN (0, 1)),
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
    forecast INTEGER NOT NULL DEFAULT 0
        CONSTRAINT weather_observations_forecast_bool CHECK (forecast IN (0, 1)),
    extra TEXT NOT NULL DEFAULT '{}'
        CONSTRAINT weather_observations_extra_json CHECK (json_valid(extra)),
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
    analysis_state TEXT NOT NULL DEFAULT '{}'
        CONSTRAINT recordings_analysis_state_json CHECK (json_valid(analysis_state)),
    -- 0: named while the system clock was unsynchronised (Issue 002)
    clock_synced INTEGER NOT NULL DEFAULT 1
        CONSTRAINT recordings_clock_synced_bool CHECK (clock_synced IN (0, 1))
) STRICT;

CREATE INDEX ix_recordings_started_at ON recordings (started_at);
CREATE INDEX ix_recordings_microphone_id ON recordings (microphone_id);
CREATE UNIQUE INDEX ix_recordings_raw_path
    -- One row per segment: both streams share the segment's name and the raw
    -- stream is always recorded (ADR-0011), so the raw path names the segment.
    ON recordings (raw_path);
CREATE UNIQUE INDEX ix_recordings_processed_path ON recordings (processed_path);
CREATE INDEX ix_recordings_analysis_pending
    -- Worker Pull: oldest recordings still on disk
    ON recordings (started_at) WHERE deleted_at IS NULL;
CREATE INDEX ix_recordings_upload_pending
    -- Upload Worker: oldest recordings not yet uploaded
    ON recordings (started_at) WHERE uploaded_at IS NULL AND deleted_at IS NULL;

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
    details TEXT NOT NULL DEFAULT '{}'
        CONSTRAINT detections_details_json CHECK (json_valid(details)),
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

CREATE TABLE detection_rollups (
    -- Detections per hour, microphone, species, model, clock state and
    -- confidence band: the station's long-term statistics (ADR-0037). Whoever
    -- inserts detections adds them here in the same transaction
    -- (silvasonic.core.database.rollups). No row refers to a detection or a
    -- recording, so the counts stay when old detections go. The model is
    -- part of the key: counts of two models are never added up unasked, and
    -- the model names the label set the species comes from. Clock state and
    -- confidence band keep what the counts cannot regain once the detections
    -- are gone. The primary key is the table (WITHOUT ROWID): a time range
    -- reads it in order.
    --
    -- Start of the UTC hour that holds the detections' started_at
    hour_started_at INTEGER NOT NULL
        CONSTRAINT detection_rollups_hour_started_at_full_hour
        CHECK (hour_started_at % 3600000000 = 0),
    microphone_id TEXT NOT NULL REFERENCES microphones (id),
    species_id TEXT NOT NULL REFERENCES species (id),
    model_id TEXT NOT NULL REFERENCES analysis_models (id),
    -- The recording's clock state (recordings.clock_synced)
    clock_synced INTEGER NOT NULL
        CONSTRAINT detection_rollups_clock_synced_bool CHECK (clock_synced IN (0, 1)),
    -- The tenth of the confidence: band b holds b/10 <= confidence < (b+1)/10,
    -- band 9 holds 1.0 as well
    confidence_band INTEGER NOT NULL
        CONSTRAINT detection_rollups_confidence_band_tenth CHECK (confidence_band BETWEEN 0 AND 9),
    detection_count INTEGER NOT NULL
        CONSTRAINT detection_rollups_detection_count_positive CHECK (detection_count > 0),
    PRIMARY KEY (
        hour_started_at, microphone_id, species_id, model_id, clock_synced, confidence_band
    )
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
    success INTEGER NOT NULL CONSTRAINT uploads_success_bool CHECK (success IN (0, 1)),
    error_message TEXT,
    -- Which file of the recording (ADR-0011): its raw or its processed stream
    -- (ADR-0040); NULL for an attempt that names neither
    stream TEXT CONSTRAINT uploads_stream_known CHECK (stream IN ('raw', 'processed'))
) STRICT;

CREATE INDEX ix_uploads_recording_id ON uploads (recording_id);
CREATE INDEX ix_uploads_attempted_at ON uploads (attempted_at DESC);

CREATE VIEW switch_intervals AS
-- Each state of a microphone or module from its switch to the next one
-- (ended_at NULL: the state it is in now). active: a module switched on, or
-- a microphone switched on and enrolled, the state the Controller records
-- from. "On at t" is active AND started_at <= t AND (ended_at IS NULL OR
-- ended_at > t). Intervals follow the order of writing; their times are what
-- the clock said, so after a clock set late one can end before it starts.
SELECT
    id AS switch_id,
    subject,
    subject_id,
    enabled,
    enrollment_state,
    enabled = 1 AND (subject = 'module' OR enrollment_state = 'enrolled') AS active,
    switched_at AS started_at,
    lead(switched_at) OVER subject_order AS ended_at,
    estimated
FROM switches
WINDOW subject_order AS (PARTITION BY subject, subject_id ORDER BY id);

CREATE VIEW switched_on AS
-- When each microphone and module was last switched on: the start of its
-- latest active interval that follows an inactive one, or none. on_now: it
-- is active still. A subject never active has no row.
WITH changes AS (
    SELECT
        switch_id,
        subject,
        subject_id,
        active,
        started_at,
        estimated,
        lag(active) OVER (PARTITION BY subject, subject_id ORDER BY switch_id) AS was_active,
        last_value(active) OVER (
            PARTITION BY subject, subject_id ORDER BY switch_id
            ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING
        ) AS active_now
    FROM switch_intervals
)
SELECT subject, subject_id, started_at AS switched_on_at, active_now AS on_now, estimated
FROM changes
WHERE switch_id IN (
    SELECT max(switch_id)
    FROM changes
    WHERE active = 1 AND was_active IS NOT 1
    GROUP BY subject, subject_id
);
