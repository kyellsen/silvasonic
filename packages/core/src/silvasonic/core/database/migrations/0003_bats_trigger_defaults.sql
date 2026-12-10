-- 0003: raise the bats activity trigger's factory defaults on stations seeded
-- before the revision (16 dB -> 23 dB, 9 kHz -> 15 kHz).

UPDATE settings
    -- Each field updates on its own only when it still holds the old factory
    -- default; an operator's own value stays untouched. One UPDATE bumps
    -- revision once (via settings_revision) when either or both fields change,
    -- and touches nothing otherwise.
    SET value = CASE
        WHEN json_type(value, '$.trigger_min_frequency_hz') IN ('integer', 'real')
            AND json_extract(value, '$.trigger_min_frequency_hz') = 9000.0
        THEN json_set(
            CASE
                WHEN json_type(value, '$.trigger_threshold_db') IN ('integer', 'real')
                    AND json_extract(value, '$.trigger_threshold_db') = 16.0
                THEN json_set(value, '$.trigger_threshold_db', 23.0)
                ELSE value
            END,
            '$.trigger_min_frequency_hz',
            15000.0
        )
        ELSE json_set(value, '$.trigger_threshold_db', 23.0)
    END
    WHERE section = 'bats'
        AND (
            (
                json_type(value, '$.trigger_threshold_db') IN ('integer', 'real')
                AND json_extract(value, '$.trigger_threshold_db') = 16.0
            )
            OR (
                json_type(value, '$.trigger_min_frequency_hz') IN ('integer', 'real')
                AND json_extract(value, '$.trigger_min_frequency_hz') = 9000.0
            )
        );
