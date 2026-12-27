-- 0005_station_reporting_since: record when a delivered station first reported
-- from the field so a duplicate seen only on the bench is not pushed once
-- reporting begins.

ALTER TABLE stations ADD COLUMN reporting_since INTEGER;
