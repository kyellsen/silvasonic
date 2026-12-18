-- 0007: pre-NTP timestamp correction metadata and run ordering on recordings
-- (segment-journal v1.1.0 clock_reanchor).

ALTER TABLE recordings ADD COLUMN original_started_at INTEGER;

ALTER TABLE recordings ADD COLUMN time_quality TEXT NOT NULL DEFAULT 'synced'
    CONSTRAINT recordings_time_quality_known CHECK (
        time_quality IN ('synced', 'corrected', 'unsynced')
    );

ALTER TABLE recordings ADD COLUMN run_id TEXT;

ALTER TABLE recordings ADD COLUMN sequence INTEGER;

UPDATE recordings SET time_quality = 'unsynced' WHERE clock_synced = 0;

WITH stems AS (
    SELECT
        id,
        CASE
            WHEN raw_path GLOB '*_unsynced.flac' THEN substr(raw_path, 1, length(raw_path) - 14)
            WHEN raw_path GLOB '*_unsynced.wav' THEN substr(raw_path, 1, length(raw_path) - 13)
            WHEN raw_path GLOB '*.flac' THEN substr(raw_path, 1, length(raw_path) - 5)
            WHEN raw_path GLOB '*.wav' THEN substr(raw_path, 1, length(raw_path) - 4)
        END AS stem
    FROM recordings
    WHERE run_id IS NULL AND sequence IS NULL
),
parsed AS (
    SELECT
        id,
        substr(stem, -17, 8) AS run_id,
        CAST(substr(stem, -8, 8) AS INTEGER) AS sequence
    FROM stems
    WHERE stem GLOB '*[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]-[0-9][0-9]-[0-9][0-9]Z_*s_[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]_[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]'
)
UPDATE recordings
SET
    run_id = (SELECT run_id FROM parsed WHERE parsed.id = recordings.id),
    sequence = (SELECT sequence FROM parsed WHERE parsed.id = recordings.id)
WHERE id IN (SELECT id FROM parsed);

CREATE INDEX ix_recordings_unsynced_run
    -- Indexer retroactive clock_reanchor lookup: only unsynced rows of a run.
    ON recordings (microphone_id, run_id, sequence)
    WHERE time_quality = 'unsynced' AND run_id IS NOT NULL;
