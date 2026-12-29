-- 0006_daily_category_counts: per-category counts per station and day
-- (milestone v0.16.0 Phase 1).
--
-- daily_counts.has_categories distinguishes a day whose groups were counted
-- (1, including an empty list when nothing was heard) from one reported
-- without per-group counts (0, e.g. an older station or a pre-0006 row).

ALTER TABLE daily_counts ADD COLUMN has_categories INTEGER NOT NULL DEFAULT 0
    CONSTRAINT daily_counts_has_categories_bool CHECK (has_categories IN (0, 1));

CREATE TABLE daily_category_counts (
    station_id TEXT NOT NULL,
    day_start INTEGER NOT NULL,
    category TEXT NOT NULL,
    record_type TEXT NOT NULL
        CONSTRAINT daily_category_counts_record_type CHECK (record_type IN ('species', 'sound_class')),
    detection_count INTEGER NOT NULL
        CONSTRAINT daily_category_counts_detection_count_nonneg CHECK (detection_count >= 0),
    species_count INTEGER NOT NULL
        CONSTRAINT daily_category_counts_species_count_nonneg CHECK (species_count >= 0),
    PRIMARY KEY (station_id, day_start, category),
    FOREIGN KEY (station_id, day_start)
        REFERENCES daily_counts (station_id, day_start) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;
