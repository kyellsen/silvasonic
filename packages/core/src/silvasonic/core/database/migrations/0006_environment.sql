-- 0006: replace weather_observations with the long-form environmental data
-- model: environment_sources, environment_series, environment_fetches and
-- environment_observations (ADR-0053).

-- Guard: refuse to drop weather_observations while it holds any row. The table
-- is empty on every station; a station where it is not must be inspected
-- instead of silently emptied.
CREATE TRIGGER _guard_weather_observations_empty
BEFORE DELETE ON weather_observations
BEGIN
    SELECT RAISE(
        ABORT,
        'weather_observations is not empty: inspect its rows before migrating to schema version 6'
    );
END;

DELETE FROM weather_observations WHERE 1 = 1;

DROP TRIGGER _guard_weather_observations_empty;

DROP TABLE weather_observations;

CREATE TABLE environment_sources (
    -- One origin of environmental values: a local sensor, a weather service
    -- station or a weather model grid cell (ADR-0053 §2.1).
    id TEXT NOT NULL PRIMARY KEY DEFAULT (lower(
        printf('%012x', CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER))
        || '7' || substr(hex(randomblob(2)), 2, 3)
        || substr('89ab', 1 + abs(random()) % 4, 1) || substr(hex(randomblob(2)), 2, 3)
        || hex(randomblob(6))
    )),
    kind TEXT NOT NULL
        CONSTRAINT environment_sources_kind_known
        CHECK (kind IN ('sensor', 'provider_station', 'model_grid')),
    provider TEXT NOT NULL
        CONSTRAINT environment_sources_provider_nonempty CHECK (length(provider) > 0),
    provider_id TEXT NOT NULL
        CONSTRAINT environment_sources_provider_id_nonempty CHECK (length(provider_id) > 0),
    name TEXT NOT NULL
        CONSTRAINT environment_sources_name_nonempty CHECK (length(name) > 0),
    latitude REAL
        CONSTRAINT environment_sources_latitude_range
        CHECK (latitude IS NULL OR (latitude >= -90.0 AND latitude <= 90.0)),
    longitude REAL
        CONSTRAINT environment_sources_longitude_range
        CHECK (longitude IS NULL OR (longitude >= -180.0 AND longitude <= 180.0)),
    elevation_m REAL,
    distance_m REAL
        CONSTRAINT environment_sources_distance_m_nonnegative
        CHECK (distance_m IS NULL OR distance_m >= 0.0),
    attribution TEXT,
    -- Kind-specific metadata (e.g. a sensor's driver and bus address)
    profile TEXT NOT NULL DEFAULT '{}'
        CONSTRAINT environment_sources_profile_json CHECK (json_valid(profile)),
    created_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER)),
    updated_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER)),
    CONSTRAINT environment_sources_position_pair CHECK ((latitude IS NULL) = (longitude IS NULL)),
    UNIQUE (provider, provider_id)
) STRICT;

CREATE TABLE environment_series (
    -- One environmental quantity as one source delivers it (ADR-0053 §2.2).
    -- The unit lives here (UCUM code from silvasonic.core.schemas.quantities)
    -- as the long-table exception to ADR-0033's column-name unit rule.
    id TEXT NOT NULL PRIMARY KEY DEFAULT (lower(
        printf('%012x', CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER))
        || '7' || substr(hex(randomblob(2)), 2, 3)
        || substr('89ab', 1 + abs(random()) % 4, 1) || substr(hex(randomblob(2)), 2, 3)
        || hex(randomblob(6))
    )),
    source_id TEXT NOT NULL REFERENCES environment_sources (id) ON DELETE CASCADE,
    quantity TEXT NOT NULL
        CONSTRAINT environment_series_quantity_nonempty CHECK (length(quantity) > 0),
    unit TEXT NOT NULL
        CONSTRAINT environment_series_unit_nonempty CHECK (length(unit) > 0),
    aggregation TEXT NOT NULL
        CONSTRAINT environment_series_aggregation_known
        CHECK (aggregation IN ('instant', 'mean', 'sum', 'min', 'max')),
    interval_s INTEGER
        CONSTRAINT environment_series_interval_s_positive
        CHECK (interval_s IS NULL OR interval_s > 0),
    height_m REAL,
    created_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER)),
    CONSTRAINT environment_series_aggregation_interval
        CHECK ((aggregation = 'instant') = (interval_s IS NULL)),
    UNIQUE (source_id, quantity, aggregation, interval_s, height_m)
) STRICT;

CREATE INDEX ix_environment_series_quantity
    -- All series delivering one quantity across sources (ADR-0053 §2.4).
    ON environment_series (quantity, source_id);

CREATE TRIGGER environment_series_unique_insert
-- SQLite UNIQUE treats NULLs as distinct; enforce NULL-safe identity on
-- (source_id, quantity, aggregation, interval_s, height_m).
BEFORE INSERT ON environment_series
BEGIN
    SELECT RAISE(
        ABORT,
        'UNIQUE constraint failed: environment_series (source_id, quantity, aggregation, interval_s, height_m)'
    )
    WHERE EXISTS (
        SELECT 1 FROM environment_series
        WHERE source_id = NEW.source_id
          AND quantity = NEW.quantity
          AND aggregation = NEW.aggregation
          AND interval_s IS NEW.interval_s
          AND height_m IS NEW.height_m
    );
END;

CREATE TRIGGER environment_series_unique_update
-- Keep NULL-safe identity on updates to key columns.
BEFORE UPDATE OF source_id, quantity, aggregation, interval_s, height_m ON environment_series
BEGIN
    SELECT RAISE(
        ABORT,
        'UNIQUE constraint failed: environment_series (source_id, quantity, aggregation, interval_s, height_m)'
    )
    WHERE EXISTS (
        SELECT 1 FROM environment_series
        WHERE id != NEW.id
          AND source_id = NEW.source_id
          AND quantity = NEW.quantity
          AND aggregation = NEW.aggregation
          AND interval_s IS NEW.interval_s
          AND height_m IS NEW.height_m
    );
END;

CREATE TABLE environment_fetches (
    -- Provenance record of one fetch from a provider or model (ADR-0053 §2.2).
    -- Missing values inside a completed fetched window mean the source had none
    -- for the series or datasets covered by that fetch (recorded in options when
    -- fetched per dataset; [window_from_at, window_to_at) for instant series,
    -- (window_from_at, window_to_at] for aggregated end-of-interval series).
    id TEXT NOT NULL PRIMARY KEY DEFAULT (lower(
        printf('%012x', CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER))
        || '7' || substr(hex(randomblob(2)), 2, 3)
        || substr('89ab', 1 + abs(random()) % 4, 1) || substr(hex(randomblob(2)), 2, 3)
        || hex(randomblob(6))
    )),
    source_id TEXT NOT NULL REFERENCES environment_sources (id) ON DELETE CASCADE,
    window_from_at INTEGER NOT NULL,
    window_to_at INTEGER NOT NULL,
    fetched_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER)),
    adapter TEXT NOT NULL
        CONSTRAINT environment_fetches_adapter_nonempty CHECK (length(adapter) > 0),
    adapter_version TEXT NOT NULL
        CONSTRAINT environment_fetches_adapter_version_nonempty
        CHECK (length(adapter_version) > 0),
    library TEXT NOT NULL
        CONSTRAINT environment_fetches_library_nonempty CHECK (length(library) > 0),
    library_version TEXT NOT NULL
        CONSTRAINT environment_fetches_library_version_nonempty
        CHECK (length(library_version) > 0),
    options TEXT NOT NULL DEFAULT '{}'
        CONSTRAINT environment_fetches_options_json CHECK (json_valid(options)),
    row_count INTEGER NOT NULL
        CONSTRAINT environment_fetches_row_count_nonnegative CHECK (row_count >= 0),
    outcome TEXT NOT NULL
        CONSTRAINT environment_fetches_outcome_known
        CHECK (outcome IN ('success', 'empty', 'partial', 'failed', 'superseded')),
    error_message TEXT,
    CONSTRAINT environment_fetches_window_order CHECK (window_from_at < window_to_at)
) STRICT;

CREATE INDEX ix_environment_fetches_source_id
    -- Write-lock ordering of fetches per source and covering lookup of later overlapping fetches.
    ON environment_fetches (source_id, id, window_from_at, window_to_at);

CREATE INDEX ix_environment_fetches_source_fetched_at
    -- Newest fetch of one source.
    ON environment_fetches (source_id, fetched_at DESC);

CREATE INDEX ix_environment_fetches_source_window
    -- Fetched windows of one source, to tell a missing provider value from an unfetched gap.
    ON environment_fetches (source_id, window_from_at, window_to_at);

CREATE TABLE environment_observations (
    -- One environmental value in UTC microseconds (ADR-0053 §2.2).
    -- For an aggregated series observed_at is the end of the interval.
    -- WITHOUT ROWID stores the table directly in its PRIMARY KEY (series_id, observed_at)
    -- B-tree with no duplicate primary-key index, serving both §2.4 read patterns:
    -- newest value per series (ORDER BY observed_at DESC LIMIT 1) and a series'
    -- values in a time range.
    series_id TEXT NOT NULL REFERENCES environment_series (id) ON DELETE CASCADE,
    observed_at INTEGER NOT NULL,
    value REAL NOT NULL
        CONSTRAINT environment_observations_value_finite
        CHECK (value > -1e999 AND value < 1e999),
    quality TEXT NOT NULL DEFAULT 'unchecked'
        CONSTRAINT environment_observations_quality_known
        CHECK (quality IN ('unchecked', 'checked', 'suspect')),
    fetch_id TEXT REFERENCES environment_fetches (id) ON DELETE SET NULL,
    PRIMARY KEY (series_id, observed_at)
) STRICT, WITHOUT ROWID;

CREATE INDEX ix_environment_observations_fetch_id
    -- Provenance lookup and ON DELETE SET NULL without scanning sensor rows.
    ON environment_observations (fetch_id)
    WHERE fetch_id IS NOT NULL;
