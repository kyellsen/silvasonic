-- 0003_alert_damping: track resolve hold and held pushes on alerts (ADR-0047 §2.6).
--
-- An alert opened from a station's report resolves only after its condition has
-- been absent for the configured hold time (absent_since).  An alert raised while
-- over the push budget stays stored with push_held = 1: it is pushed once if still
-- active when the budget allows, and never pushed if it resolves while held.
ALTER TABLE alerts ADD COLUMN absent_since INTEGER;

ALTER TABLE alerts ADD COLUMN push_held INTEGER NOT NULL DEFAULT 0
    CONSTRAINT alerts_push_held_bool CHECK (push_held IN (0, 1));
