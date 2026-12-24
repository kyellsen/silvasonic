// The Console's reading of a fleet server's stations (fleet-openapi.yaml,
// `FleetStation`): the order of the list, the tone of a station's state, the
// zone its times are told in, and the names of microphones for alerts.
import type { FleetSchemas } from "#lib/api/fleet.ts";
import { formatNumber } from "#lib/format/number.ts";
import { knownZone } from "#lib/format/time.ts";
import type { Tone } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";

type FleetStation = FleetSchemas["FleetStation"];

/** Seconds between station clock and server clock from which a station is degraded. */
export const CLOCK_OFFSET_LIMIT_S = 30;

/** The order of concern: a station out of contact first, one in order last. */
const CONCERN: Record<string, number> = { silent: 0, error: 1, degraded: 2, ok: 3 };

/** Stations by concern, then by name; a state the app does not know comes before `ok`. */
export function byConcern(a: FleetStation, b: FleetStation): number {
  const rank = (station: FleetStation) => CONCERN[station.state] ?? 2.5;
  return rank(a) - rank(b) || a.name.localeCompare(b.name);
}

/** The dot of a station's state as the server judges it; out of contact is as bad as a fault. */
export function stateTone(state: string): Tone | "unknown" {
  switch (state) {
    case "ok":
      return "success";
    case "degraded":
      return "warning";
    case "error":
    case "silent":
      return "danger";
    default:
      return "unknown";
  }
}

/**
 * The zone a station's times are told in, in the server's order: the zone of
 * its detection timeline, then the station's own, each only if the browser
 * knows it. Null when neither is known: the card then tells UTC and says so.
 */
export function zoneOf(station: FleetStation): string | null {
  return (
    knownZone(station.report?.detection_timeline?.timezone) ??
    knownZone(station.report?.station.timezone)
  );
}

/** A microphone's name as the last report of any station names it, or null. */
export function microphoneNameIn(stations: FleetStation[], id: string): string | null {
  for (const station of stations) {
    const found = station.report?.microphones?.find((microphone) => microphone.id === id);
    if (found) return found.name;
  }
  return null;
}

export interface ClockInfo {
  synced: boolean | null;
  offsetS: number | null;
  off: boolean;
}

/** What a station's report and arrival offset say about its clock. */
export function clockInfo(station: FleetStation): ClockInfo {
  const synced = station.report?.status?.clock.synced ?? null;
  const offsetS = station.clock_offset_s;
  const off = offsetS !== null && Math.abs(offsetS) > CLOCK_OFFSET_LIMIT_S;
  return { synced, offsetS, off };
}

/** Short human-readable summary of a station's clock, or null if unknown. */
export function formatClockSummary(station: FleetStation, locale: string): string | null {
  const { synced, offsetS, off } = clockInfo(station);
  if (off && offsetS !== null) {
    return m.fleet_clock_offset({ seconds: formatNumber(Math.round(Math.abs(offsetS)), locale) });
  }
  if (synced === false) return m.fleet_clock_unsynced();
  if (synced === true) return m.fleet_clock_synced();
  return null;
}

export interface DayCount {
  detections: number;
  species: number;
}

function calendarDay(date: Date, timeZone: string): string {
  return new Intl.DateTimeFormat("en-CA", {
    timeZone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(date);
}

/**
 * Today's detections and species from the station's reported daily timeline,
 * matched in the station's time zone. Null if the report carries no timeline.
 */
export function detectionsToday(station: FleetStation, now: Date): DayCount | null {
  const timeline = station.report?.detection_timeline;
  if (!timeline) return null;
  const zone = zoneOf(station) ?? "UTC";
  const today = calendarDay(now, zone);
  const bucket = timeline.items.find((item) => calendarDay(new Date(item.start), zone) === today);
  return {
    detections: bucket?.detection_count ?? 0,
    species: bucket?.species_count ?? 0,
  };
}

/** Software version reported by the station (`report.station.software.version`). */
export function softwareVersionOf(station: FleetStation): string | null {
  const version = station.report?.station.software?.version;
  return typeof version === "string" && version.trim() !== "" ? version : null;
}

/** Count of reports the station could not deliver before its last contact (`report.dropped_count`). */
export function droppedReportsCount(station: FleetStation): number {
  const count = station.report?.dropped_count;
  return typeof count === "number" && Number.isFinite(count) && count > 0 ? Math.round(count) : 0;
}

/**
 * State marking for dropped reports: warning while any report was dropped
 * (or hollow `"unknown"` while the page is showing stale data), null when zero.
 */
export function droppedReportsTone(count: number, past = false): Tone | "unknown" | null {
  if (count <= 0) return null;
  return past ? "unknown" : "warning";
}
