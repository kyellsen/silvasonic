-- A station database at schema version 7 (migrations/0007_recording_time_quality.sql):
-- at least one row in every table, every column of them filled once, and
-- every field of every settings section at a value that is not its default.
--
-- It stands for the databases that exist in the field at that version. The
-- upgrade test loads it into a database built from the files up to 0007,
-- runs the migration step and compares what arrives at the newest version
-- (packages/core/tests/integration/test_schema_upgrade.py).
--
-- FROZEN: never edited. A release that adds a migration adds v<NNNN>.sql for
-- its own version beside this file.

INSERT INTO microphone_profiles (slug, name, description, config, built_in) VALUES
    ('fixture_profile', 'Fixture Profile', 'A profile only the fixture has',
     '{"audio": {"sample_rate_hz": 384000, "channels": 1}}', 1);

INSERT INTO microphones (
    id, hardware_id, name, serial_number, model, connection_state, enrollment_state,
    first_seen_at, last_seen_at, enabled, profile_slug, hardware, workspace_name
) VALUES (
    '019ad5c0000070008000000000000001', '0869:0389-FIXTURE1', 'Garden', 'FIXTURE1',
    'Fixture Microphone', 'connected', 'enrolled', 1764547200000000, 1764633600000000, 0,
    'fixture_profile', '{"vendor_id": "0869", "product_id": "0389"}', 'fixture-profile-fixt'
);

INSERT INTO settings (section, value, revision, updated_at) VALUES
    ('station',
     '{"id": "019ad5c0-0000-7000-8000-0000000000aa", "name": "Fixture Station", "latitude": 54.5, "longitude": 4.5, "timezone": "Europe/Berlin"}',
     3, 1764547200000001),
    ('recording',
     '{"auto_enrollment": false, "max_microphones": 3}',
     2, 1764547200000002),
    ('storage',
     '{"warning_percent": 60.0, "critical_percent": 75.0, "emergency_percent": 85.0, "cleanup_interval_s": 120, "cleanup_batch_files": 25, "index_interval_s": 5.0, "detection_max_age_days": 365, "detection_cleanup_batch_rows": 250, "wal_checkpoint_interval_s": 600}',
     4, 1764547200000003),
    ('sync',
     '{"poll_interval_s": 45, "bandwidth_limit_bytes_per_s": 524288, "window": {"start": "22:00", "end": "06:00"}, "remote_type": "webdav", "remote_name": "fixture-remote", "remote_config": {"url": "https://example.invalid/dav", "user": "enc:fixture-user", "pass": "enc:fixture-pass"}, "archive": {"release_silent": ["fixture-hw-1"], "analysis_wait_h": 12.0, "budget_bytes": 1000000000000, "budget_start": "2027-01-01", "budget_end": "2027-03-31"}}',
     5, 1764547200000004),
    ('birdnet',
     '{"model": "birdnet-plus-3.0-10k-bnl", "min_confidence": 0.5, "clip_padding_s": 1.5, "overlap_s": 1.0, "sensitivity": 1.25, "thread_count": 2, "processing_order": "newest_first"}',
     6, 1764547200000005),
    ('bats',
     '{"min_confidence": 0.6, "clip_padding_s": 0.5, "thread_count": 2, "processing_order": "newest_first", "trigger_threshold_db": 18.0, "trigger_min_frequency_hz": 12000.0}',
     7, 1764547200000011);

INSERT INTO modules (id, enabled, updated_at) VALUES
    ('birdnet', 0, 1764547200000006),
    ('cloud_sync', 1, 1764547200000007);

INSERT INTO users (
    id, username, password_hash, active, role, display_name, language, totp_enabled,
    last_login_at, created_at, updated_at
) VALUES (
    '019ad5c0000070008000000000000002', 'fixture-admin',
    '$argon2id$v=19$m=65536,t=3,p=4$Zml4dHVyZS1zYWx0LW5vdC1yZWFs$Zml4dHVyZS1oYXNoLW5vdC1hLXBhc3N3b3Jk',
    1, 'admin', 'Fixture Admin', 'de', 1, 1764547200000012, 1764547200000008, 1764547200000009
);

INSERT INTO sessions (
    id, token_hash, user_id, auth_method, created_at, last_used_at, expires_at,
    user_agent, client_ip
) VALUES (
    '019ad5c0000070008000000000000010',
    'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
    '019ad5c0000070008000000000000002', 'password', 1764547200000012, 1764547200000013,
    1767139200000012, 'FixtureBrowser/1.0', '192.0.2.10'
);

INSERT INTO api_tokens (
    id, name, token_hash, token_prefix, owner_type, user_id, role, scopes,
    created_at, expires_at, last_used_at, revoked_at
) VALUES (
    '019ad5c0000070008000000000000011', 'Fixture Script',
    'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
    'sst_4f9a', 'user', '019ad5c0000070008000000000000002', 'operator', '["read"]',
    1764547200000014, 1767139200000014, 1764547200000015, 1764547200000016
), (
    '019ad5c0000070008000000000000012', 'fleet-agent',
    'cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc',
    'sst_9e01', 'station', NULL, 'viewer', '["read"]',
    1764547200000017, NULL, NULL, NULL
);

INSERT INTO auth_throttle (
    key_hash, scope, failure_timestamps, locked_until, updated_at
) VALUES (
    'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd',
    'account', '[1764547200, 1764547210]', 1764547800000000, 1764547210000000
);

INSERT INTO audit_log (
    id, occurred_at, actor_type, actor_id, actor_name, action, target_type, target_id,
    outcome, client_ip, request_id, changes
) VALUES (
    '019ad5c0000070008000000000000013', 1764547200000018, 'user',
    '019ad5c0-0000-7000-8000-000000000002', 'fixture-admin', 'auth.login', 'session',
    '019ad5c0-0000-7000-8000-000000000010', 'success', '192.0.2.10',
    '019ad5c0-0000-7000-8000-000000000099', '{"auth_method": "password"}'
);

INSERT INTO spent_setup_codes (code_hash, spent_at) VALUES (
    'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee',
    1764547200000019
);

INSERT INTO trusted_devices (
    token_hash, user_id, failed_attempts, created_at, expires_at
) VALUES (
    'ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff',
    '019ad5c0000070008000000000000002', 2, 1764547200000020, 1796083200000020
);

INSERT INTO analysis_models (
    id, analyzer, name, version, weights_sha256, license, label_set, source_url, files, created_at
) VALUES (
    'fixture-model-1-0-89abcdef', 'birdnet', 'Fixture Model', '1.0',
    '89abcdef89abcdef89abcdef89abcdef89abcdef89abcdef89abcdef89abcdef', 'CC0-1.0',
    'fixture-labels-1', 'https://example.invalid/model',
    '[{"role": "weights", "name": "fixture.tflite", "sha256": "89abcdef89abcdef89abcdef89abcdef89abcdef89abcdef89abcdef89abcdef", "size_bytes": 1024}]',
    1764547200000010
);

INSERT INTO species (
    id, analyzer, label_set, label, scientific_name, common_names, descriptions,
    description_sources, category, watched, image_path, image_source, image_author,
    image_license, image_license_url, conservation_status
) VALUES (
    'turdus-merula', 'birdnet', 'fixture-labels-1', 'Turdus merula_Common Blackbird',
    'Turdus merula', '{"en": "Common Blackbird", "de": "Amsel"}', '{"en": "A thrush."}',
    '{"en": {"url": "https://example.invalid/wiki", "license": "CC BY-SA 4.0", "license_url": "https://creativecommons.org/licenses/by-sa/4.0/"}}',
    'bird', 1, 'species/turdus-merula.jpg', 'https://example.invalid/image', 'Fixture Author',
    'CC BY 4.0', 'https://creativecommons.org/licenses/by/4.0/', 'LC'
), (
    'erithacus-rubecula', 'birdnet', 'fixture-labels-1', 'Erithacus rubecula_European Robin',
    'Erithacus rubecula', '{"en": "European Robin"}', '{}', '{}', 'bird', 0,
    NULL, NULL, NULL, NULL, NULL, NULL
);

INSERT INTO species (
    id, analyzer, label_set, label, scientific_name, common_names, descriptions, category,
    record_type
) VALUES (
    'engine', 'birdnet', 'fixture-labels-1', 'Engine_Engine', 'Engine', '{"en": "Engine"}', '{}',
    'environment', 'sound_class'
);

INSERT INTO environment_sources (
    id, kind, provider, provider_id, name, latitude, longitude, elevation_m, distance_m,
    attribution, profile, created_at, updated_at
) VALUES (
    '019ad5c0000070008000000000000020', 'provider_station', 'fixture-weather', 'FX-0001',
    'North Sea Buoy', 54.5, 4.5, 3.0, 4200.0, 'Fixture Weather Service (CC BY 4.0)',
    '{"dataset": "wind"}', 1764590000000000, 1764590400000000
), (
    '019ad5c0000070008000000000000021', 'sensor', 'local', 'i2c-1-0x44',
    'Enclosure Sensor', 0.0, 0.0, 10.0, 0.0, NULL,
    '{"driver": "sht4x", "bus": 1, "address": "0x44"}', 1764590000000001, 1764590000000001
);

INSERT INTO environment_series (
    id, source_id, quantity, unit, aggregation, interval_s, height_m, created_at
) VALUES (
    '019ad5c0000070008000000000000030', '019ad5c0000070008000000000000020',
    'wind_speed', 'm/s', 'mean', 600, 10.0, 1764590000000002
), (
    '019ad5c0000070008000000000000031', '019ad5c0000070008000000000000021',
    'air_temperature', 'Cel', 'instant', NULL, NULL, 1764590000000003
);

INSERT INTO environment_fetches (
    id, source_id, window_from_at, window_to_at, fetched_at, adapter, adapter_version,
    library, library_version, options, row_count, outcome, error_message
) VALUES (
    '019ad5c0000070008000000000000040', '019ad5c0000070008000000000000020',
    1764590400000000, 1764594000000000, 1764594300000000, 'fixture-adapter', '0.1.0',
    'fixture-lib', '1.0.0', '{"si_units": false}', 1, 'success', NULL
), (
    '019ad5c0000070008000000000000041', '019ad5c0000070008000000000000020',
    1764594000000000, 1764597600000000, 1764597900000000, 'fixture-adapter', '0.1.0',
    'fixture-lib', '1.0.0', '{"si_units": false}', 0, 'failed', 'upstream timeout'
);

INSERT INTO environment_observations (
    series_id, observed_at, value, quality, fetch_id
) VALUES (
    '019ad5c0000070008000000000000030', 1764591000000000, 4.5, 'checked',
    '019ad5c0000070008000000000000040'
), (
    '019ad5c0000070008000000000000031', 1764590400000000, 12.3, 'unchecked', NULL
);

INSERT INTO recordings (
    id, started_at, microphone_id, raw_path, processed_path, duration_s, sample_rate_hz,
    channels, raw_size_bytes, processed_size_bytes, uploaded_at, deleted_at, deletion_reason,
    analysis_state, clock_synced, original_started_at, time_quality, run_id, sequence
) VALUES (
    '019ad5c0000070008000000000000003', 1764590400000000, '019ad5c0000070008000000000000001',
    'fixture-profile-fixt/data/raw/2025-12-01T12-00-00Z_10s.wav',
    'fixture-profile-fixt/data/processed/2025-12-01T12-00-00Z_10s.wav',
    10.0, 384000, 2, 7680044, 960044, 1764594000000000, NULL, NULL,
    '{"birdnet": {"state": "done", "reason": null, "finished_at": "2025-12-01T12:01:00Z", "detection_count": 1}}',
    0, 1764590232124000, 'corrected', '145e560c', 0
), (
    '019ad5c0000070008000000000000004', 1764590410000000, '019ad5c0000070008000000000000001',
    'fixture-profile-fixt/data/raw/2025-12-01T12-00-10Z_10s.wav', NULL,
    10.0, 384000, 1, 7680044, 0, NULL, 1764676800000000, 'retention', '{}',
    1, NULL, 'synced', '145e560c', 1
);

INSERT INTO detections (
    id, started_at, ended_at, recording_id, analyzer, model_id, confidence, label, species_id,
    clip_path, details, review_state, corrected_species_id, review_note, reviewed_at, reviewed_by
) VALUES (
    '019ad5c0000070008000000000000005', 1764590403000000, 1764590406000000,
    '019ad5c0000070008000000000000003', 'birdnet', 'fixture-model-1-0-89abcdef', 0.87,
    'Turdus merula_Common Blackbird', 'turdus-merula',
    'clips/2025-12-01/019ad5c0000070008000000000000005.wav',
    '{"sensitivity": 1.25, "overlap_s": 1.0, "min_confidence": 0.5, "location_filter_active": true, "geo_model_id": "fixture-geo-1-0-01234567", "lat": 54.5, "lon": 4.5, "week": 48}',
    'rejected', 'erithacus-rubecula', 'It was the robin.', 1764600000000000,
    '019ad5c0000070008000000000000002'
);

INSERT INTO detection_rollups (
    hour_started_at, microphone_id, species_id, model_id, clock_synced, confidence_band,
    detection_count
) VALUES (
    1764590400000000, '019ad5c0000070008000000000000001', 'turdus-merula',
    'fixture-model-1-0-89abcdef', 0, 7, 3
);

INSERT INTO uploads (
    id, recording_id, attempted_at, filename, remote_path, size_bytes, success, error_message,
    stream
) VALUES (
    '019ad5c0000070008000000000000006', '019ad5c0000070008000000000000003', 1764593000000000,
    '2025-12-01T12-00-00Z_10s.flac', NULL, 512000, 0, 'connection refused', 'raw'
), (
    '019ad5c0000070008000000000000007', '019ad5c0000070008000000000000003', 1764594000000000,
    '2025-12-01T12-00-00Z_10s.flac', 'silvasonic/fixture/2025-12-01T12-00-00Z_10s.flac', 512000,
    1, NULL, 'processed'
);

-- The triggers on microphones and modules wrote a switch for each row above.
-- One more, as a migration that starts the history of an older row writes it.
INSERT INTO switches (subject, subject_id, enabled, enrollment_state, switched_at, estimated)
VALUES ('microphone', '019ad5c0000070008000000000000001', 1, 'enrolled', 1764547200000000, 1);
