// The Console's reading of a fleet server's stations (fleet-openapi.yaml,
// `FleetStation`): the order of the list, the tone of a station's state, the
// zone its times are told in, and the names of microphones for alerts.
import type { FleetSchemas } from "#lib/api/fleet.ts";
import { knownZone } from "#lib/format/time.ts";
import type { Tone } from "#lib/labels.ts";

type FleetStation = FleetSchemas["FleetStation"];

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
    knownZone(station.report.detection_timeline?.timezone) ??
    knownZone(station.report.station.timezone)
  );
}

/** A microphone's name as the last report of any station names it, or null. */
export function microphoneNameIn(stations: FleetStation[], id: string): string | null {
  for (const station of stations) {
    const found = station.report.microphones?.find((microphone) => microphone.id === id);
    if (found) return found.name;
  }
  return null;
}
