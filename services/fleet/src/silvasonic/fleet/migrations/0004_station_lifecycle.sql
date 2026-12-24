-- 0004_station_lifecycle: station lifecycle before first report and board
-- serial tracking for duplicate identity detection (ADR-0057 §2.3, §2.7).
--
-- Rebuilds `stations` to:
--   * drop NOT NULL on the six report columns so a station can be registered
--     (`prepared`) before its first report arrives;
--   * add eight columns: lifecycle, group_name, prepared_at, registered_name,
--     board_serial, previous_board_serial, board_serial_changed_at and
--     duplicate_seen_at;
--   * preserve every existing station row as `lifecycle = 'reporting'` without
--     breaking foreign key references from station_tokens, report_samples,
--     daily_counts or alerts.
--
-- The runner executes this file in one BEGIN IMMEDIATE transaction with
-- foreign_keys = OFF and checks PRAGMA foreign_key_check afterwards.

CREATE TABLE stations_new (
    id TEXT NOT NULL PRIMARY KEY,
    name TEXT NOT NULL,
    -- Server clock; NULL until the first report arrives
    first_report_at INTEGER,
    last_report_at INTEGER,
    -- Station clock of the last report; NULL until the first report arrives
    last_sent_at INTEGER,
    -- Arrival minus last_sent_at, in seconds; NULL until the first report arrives
    clock_offset_s REAL,
    -- What the last report says: ok | degraded | error; NULL until first report
    report_state TEXT,
    report TEXT CONSTRAINT stations_report_json CHECK (report IS NULL OR json_valid(report)),
    -- Station lifecycle: prepared | delivered | reporting | retired
    lifecycle TEXT NOT NULL DEFAULT 'reporting'
        CONSTRAINT stations_lifecycle_enum
        CHECK (lifecycle IN ('prepared', 'delivered', 'reporting', 'retired')),
    -- Operator group label (ADR-0057 §2.3, §2.7)
    group_name TEXT,
    -- Server clock when registered via PUT /stations/{station_id}
    prepared_at INTEGER,
    -- Name given at registration; kept beside name (last reported)
    registered_name TEXT,
    -- Board serial tracking for duplicate identity detection (ADR-0057 §2.3)
    board_serial TEXT,
    previous_board_serial TEXT,
    board_serial_changed_at INTEGER,
    duplicate_seen_at INTEGER
) STRICT;

INSERT INTO stations_new (
    id,
    name,
    first_report_at,
    last_report_at,
    last_sent_at,
    clock_offset_s,
    report_state,
    report,
    lifecycle
)
SELECT
    id,
    name,
    first_report_at,
    last_report_at,
    last_sent_at,
    clock_offset_s,
    report_state,
    report,
    'reporting'
FROM stations;

DROP TABLE stations;

ALTER TABLE stations_new RENAME TO stations;

CREATE INDEX stations_name ON stations (name COLLATE NOCASE, id);

CREATE UNIQUE INDEX stations_registered_name ON stations (registered_name)
WHERE registered_name IS NOT NULL;

-- Alerts raised while a station is prepared or delivered (or resolved on
-- retirement) never send push messages, independent of the hourly push budget
-- (push_held).
ALTER TABLE alerts ADD COLUMN suppress_push INTEGER NOT NULL DEFAULT 0
    CONSTRAINT alerts_suppress_push_bool CHECK (suppress_push IN (0, 1));

DROP INDEX alerts_pending_raise;
CREATE INDEX alerts_pending_raise ON alerts (raised_at, id)
WHERE resolved_at IS NULL AND raise_notified_at IS NULL AND suppress_push = 0;

DROP INDEX alerts_pending_resolve;
CREATE INDEX alerts_pending_resolve ON alerts (raised_at, id)
WHERE resolved_at IS NOT NULL AND resolve_notified_at IS NULL AND push_held = 0 AND suppress_push = 0;
