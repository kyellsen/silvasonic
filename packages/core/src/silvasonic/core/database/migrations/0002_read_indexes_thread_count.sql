-- 0002: indexes for the reads of the Station API (ADR-0032), and the stored
-- thread_count of the analysis workers bounded to the models' maximum.

CREATE INDEX ix_recordings_microphone_id_started_at
    -- A microphone's newest and first segment, and a time window of one
    -- microphone, as one seek (status, coverage). Its prefix serves every
    -- lookup by microphone_id alone, the foreign key's included.
    ON recordings (microphone_id, started_at);

DROP INDEX ix_recordings_microphone_id;

CREATE INDEX ix_uploads_success_attempted_at
    -- The newest successful and the newest failed upload as one seek (sync
    -- status, alerts, modules on every request).
    ON uploads (success, attempted_at);

UPDATE settings
    -- thread_count is at most 4 in BirdnetSettings and BatsSettings: a value
    -- stored above it would cost the whole field on every read. A number
    -- above 4 becomes 4; any other value stays as it is. The revision
    -- trigger bumps each row it changes, so an If-Match on the old one fails.
    SET value = json_set(value, '$.thread_count', 4)
    WHERE section IN ('birdnet', 'bats')
        AND json_type(value, '$.thread_count') IN ('integer', 'real')
        AND json_extract(value, '$.thread_count') > 4;
