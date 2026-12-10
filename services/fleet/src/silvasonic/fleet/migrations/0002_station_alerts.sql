-- 0002_station_alerts: track a station's own critical alerts (ADR-0047 §2.6, Phase 6b)
-- and index resolved alerts for daily pruning.
--
-- A station alert is recognised across reports by its own id (alert_id:
-- UUIDv5 of station, code and subject); the row the fleet server keeps has
-- its own UUIDv7 id, as every occurrence does.  NULL for alerts the fleet
-- server judges itself (station.silent, recording.stalled).
ALTER TABLE alerts ADD COLUMN source_alert_id TEXT;

-- At most one active fleet row per station and station alert id.
CREATE UNIQUE INDEX alerts_active_source ON alerts (station_id, source_alert_id)
WHERE resolved_at IS NULL AND source_alert_id IS NOT NULL;

-- Daily pruning of resolved alerts older than the history horizon.
CREATE INDEX alerts_resolved ON alerts (resolved_at)
WHERE resolved_at IS NOT NULL;
