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

CREATE INDEX ix_recordings_unsynced_run
    -- Indexer retroactive clock_reanchor lookup: only unsynced rows of a run.
    ON recordings (microphone_id, run_id, sequence)
    WHERE time_quality = 'unsynced' AND run_id IS NOT NULL;
