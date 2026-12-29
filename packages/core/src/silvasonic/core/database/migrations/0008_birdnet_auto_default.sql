-- 0008: retire BirdNET V2.4 — move a stored birdnet.model of 'birdnet-2.4'
-- to 'auto' and leave every other value and field untouched (ADR-0046 §6).

UPDATE settings
    -- Only updates when the birdnet row holds the retired 'birdnet-2.4' string;
    -- 'auto', every V3.0 build, missing keys and other sections stay untouched.
    -- The settings_revision trigger bumps revision once when the row changes.
    SET value = json_set(value, '$.model', 'auto')
    WHERE section = 'birdnet'
        AND json_type(value, '$.model') = 'text'
        AND json_extract(value, '$.model') = 'birdnet-2.4';
