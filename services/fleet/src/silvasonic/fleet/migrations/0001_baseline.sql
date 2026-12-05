-- 0001_baseline: the fleet server's schema as stage 1 creates it (ADR-0047 §2.5).
--
-- SQLite, names per ADR-0033, file format per ADR-0039. A new database is
-- built from this file and every file after it; an existing one has had it
-- applied if its PRAGMA user_version is 1 or more. Until the first release
-- of the fleet server this file still changes; from then on it is frozen,
-- and every change is a new file.
-- The ORM models in silvasonic.fleet.models mirror these tables.
--
-- Conventions, those of the station database:
--   * Every table is STRICT: SQLite rejects a value of the wrong type.
--   * An identifier is a UUIDv7, stored as 32 lower-case hex digits
--     (SQLAlchemy's Uuid type on SQLite). A station's id and a report's id
--     are the station's own; the server generates the others.
--   * A point in time is INTEGER microseconds since the Unix epoch, UTC
--     (silvasonic.core.database.types.UTCDateTime).
--   * A boolean is INTEGER 0 or 1.
--   * A JSON document is TEXT that must be valid JSON.
--   * Every CHECK constraint has a name, <table>_<column>_<rule>.

-- One row per station that has reported, with its last report as received.
CREATE TABLE stations (
    id TEXT NOT NULL PRIMARY KEY,
    name TEXT NOT NULL,
    -- Server clock
    first_report_at INTEGER NOT NULL,
    last_report_at INTEGER NOT NULL,
    -- Station clock of the last report
    last_sent_at INTEGER NOT NULL,
    -- Arrival minus last_sent_at, in seconds
    clock_offset_s REAL NOT NULL,
    -- What the last report says: ok | degraded | error. Silence is not
    -- stored: it follows from last_report_at and the clock.
    report_state TEXT NOT NULL,
    report TEXT NOT NULL CONSTRAINT stations_report_json CHECK (json_valid(report))
) STRICT;

-- The list of stations is ordered by name, without regard to case.
CREATE INDEX stations_name ON stations (name COLLATE NOCASE, id);

-- A credential one station reports with. A revoked token is deleted.
CREATE TABLE station_tokens (
    id TEXT NOT NULL PRIMARY KEY,
    name TEXT NOT NULL,
    -- SHA-256 of the secret, hex; the secret itself is never stored
    token_hash TEXT NOT NULL UNIQUE,
    token_prefix TEXT NOT NULL,
    -- The station whose first report bound the token
    station_id TEXT REFERENCES stations (id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    -- The last report this token delivered
    last_used_at INTEGER
) STRICT;

CREATE INDEX station_tokens_station ON station_tokens (station_id);

-- The numbers kept of every report; rows older than the history are deleted.
-- The report's id makes a second delivery recognisable.
CREATE TABLE report_samples (
    station_id TEXT NOT NULL REFERENCES stations (id) ON DELETE CASCADE,
    id TEXT NOT NULL,
    received_at INTEGER NOT NULL,
    sent_at INTEGER NOT NULL,
    state TEXT NOT NULL,
    clock_offset_s REAL NOT NULL,
    dropped_count INTEGER NOT NULL,
    recording_count INTEGER,
    expected_count INTEGER,
    clock_synced INTEGER
        CONSTRAINT report_samples_clock_synced_bool CHECK (clock_synced IN (0, 1)),
    uptime_s INTEGER,
    used_percent REAL,
    days_until_cleanup REAL,
    upload_state TEXT,
    upload_pending_count INTEGER,
    software_version TEXT,
    PRIMARY KEY (station_id, id)
) STRICT, WITHOUT ROWID;

CREATE INDEX report_samples_station_received ON report_samples (station_id, received_at);

CREATE INDEX report_samples_received ON report_samples (received_at);

-- Detections and species per day, as the station counted them. day_start is
-- the start of the day in the station's time zone.
CREATE TABLE daily_counts (
    station_id TEXT NOT NULL REFERENCES stations (id) ON DELETE CASCADE,
    day_start INTEGER NOT NULL,
    detection_count INTEGER NOT NULL,
    species_count INTEGER NOT NULL,
    PRIMARY KEY (station_id, day_start)
) STRICT, WITHOUT ROWID;

-- Conditions the server found, with the time they were raised and resolved:
-- the record of what was wrong when. The *_notified_at columns say that the
-- message for that change has left; one that could not be sent is tried again.
CREATE TABLE alerts (
    id TEXT NOT NULL PRIMARY KEY,
    station_id TEXT NOT NULL REFERENCES stations (id) ON DELETE CASCADE,
    code TEXT NOT NULL,
    severity TEXT NOT NULL,
    -- What the alert is about, e.g. microphone and its id; NULL for the station itself
    subject_type TEXT,
    subject_id TEXT,
    params TEXT NOT NULL DEFAULT '{}' CONSTRAINT alerts_params_json CHECK (json_valid(params)),
    raised_at INTEGER NOT NULL,
    resolved_at INTEGER,
    raise_notified_at INTEGER,
    resolve_notified_at INTEGER
) STRICT;

-- At most one active alert per station, code and subject.
CREATE UNIQUE INDEX alerts_active ON alerts (station_id, code, coalesce(subject_id, ''))
WHERE resolved_at IS NULL;

CREATE INDEX alerts_raised ON alerts (raised_at, id);
