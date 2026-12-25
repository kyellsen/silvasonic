// Answers of a fleet server (docs/api/fleet-openapi.yaml), written by hand in
// the contract's shapes; the types check them. No fleet server said this:
// the healthy station is the recorded one, as it would report itself with
// both microphones recording, and the silent one is made up. Times are
// counted back from the recordings' clock.
import type { components } from "../src/lib/api/fleet-schema.d.ts";
import { clock, recorded, type Schemas } from "./api.ts";

type FleetSchemas = components["schemas"];

const NOW = Date.parse(clock.now);

/** The instant `seconds` before the recordings' clock. */
function before(seconds: number): string {
  return new Date(NOW - seconds * 1000).toISOString();
}

/** A station's live status as its report carries it. */
function status(
  recording: number,
  expected: number,
  time: string,
  alerts: Schemas["StationStatus"]["alerts"],
): Schemas["StationStatus"] {
  return {
    state: recording === expected ? "ok" : "error",
    time,
    clock: { synced: true },
    uptime_s: 93_600,
    resources: {
      cpu_percent: 18.5,
      cpu_count: 4,
      memory_total_bytes: 8_000_000_000,
      memory_used_bytes: 1_800_000_000,
      temperature_c: 46.0,
    },
    storage: {
      total_bytes: recorded.storage.total_bytes,
      used_bytes: recorded.storage.used_bytes,
      free_bytes: recorded.storage.free_bytes,
      used_percent: recorded.storage.used_percent,
      retention_level: recorded.storage.retention_level,
    },
    recording: { recording_count: recording, expected_count: expected, last_segment_at: time },
    analysis: { pending_count: 2 },
    sync: { state: "idle", pending_count: null },
    alerts,
    components: [],
  };
}

const healthyAt = before(40);
const healthyMicrophones: Schemas["Microphone"][] = recorded.microphones.items.map(
  (microphone) => ({
    ...microphone,
    recording: { state: "recording", last_segment_at: before(70), failure_reason: null },
  }),
);

/** The recorded station, reporting 40 s ago with every microphone recording. */
export const healthy = {
  id: recorded.station.id,
  name: recorded.station.name,
  state: "ok",
  first_report_at: recorded.station.created_at,
  last_report_at: healthyAt,
  silent_since: null,
  clock_offset_s: 0.4,
  alerts: { critical_count: 0, warning_count: 0 },
  report: {
    id: "01a24790-1c3d-7e5f-8a9b-0c1d2e3f4a5b",
    sent_at: healthyAt,
    station: recorded.station,
    status: status(healthyMicrophones.length, healthyMicrophones.length, healthyAt, {
      critical_count: 0,
      warning_count: 0,
    }),
    microphones: healthyMicrophones,
    storage: recorded.storage,
    detection_timeline: {
      bucket: "day",
      timezone: recorded.station.timezone ?? "UTC",
      items: [
        { start: before(24 * 3600), detection_count: 318, species_count: 14 },
        { start: clock.now, detection_count: 47, species_count: 6 },
      ],
    },
    alerts: [],
    dropped_count: 0,
  },
} satisfies FleetSchemas["FleetStation"];

const silentAt = before(3 * 3600);
const silentId = "01a24760-5b2e-7c41-9e0a-3f6d2c8b1a07";

/** A station whose last report, three hours ago, said its microphone recorded. */
export const silent = {
  id: silentId,
  name: "Teich Süd",
  state: "silent",
  first_report_at: "2026-11-20T09:00:00Z",
  last_report_at: silentAt,
  silent_since: silentAt,
  clock_offset_s: -1.2,
  alerts: { critical_count: 1, warning_count: 0 },
  report: {
    id: "01a24791-2d4e-7f60-9bac-1d2e3f4a5b6c",
    sent_at: silentAt,
    station: {
      ...recorded.station,
      id: silentId,
      name: "Teich Süd",
      timezone: "Europe/Berlin",
      created_at: "2026-11-20T08:00:00Z",
    },
    status: status(1, 1, silentAt, { critical_count: 0, warning_count: 0 }),
    microphones: [
      {
        ...(recorded.microphones.items[0] as Schemas["Microphone"]),
        id: "01a24761-6c3f-7d52-8f1b-4a7e3d9c2b18",
        name: "AudioMoth USB",
        recording: {
          state: "recording",
          last_segment_at: before(3 * 3600 + 20),
          failure_reason: null,
        },
      },
    ],
    storage: recorded.storage,
    detection_timeline: null,
    alerts: [],
    dropped_count: 0,
  },
} satisfies FleetSchemas["FleetStation"];

/** The one active alert: the silent station. */
export const silentAlert: FleetSchemas["FleetAlert"] = {
  id: "01a24792-3e5f-7071-8cbd-2e3f4a5b6c7d",
  station_id: silentId,
  code: "station.silent",
  severity: "critical",
  state: "active",
  subject: null,
  params: { last_report_at: silentAt },
  raised_at: before(3 * 3600 - 600),
};

/** One existing station token for the healthy station. */
export const healthyToken: FleetSchemas["StationToken"] = {
  id: "01a24793-4f60-7182-9dce-3f4a5b6c7d8e",
  name: "Primary reporter",
  token_prefix: "sft_9c1e",
  station_id: healthy.id,
  created_at: "2026-11-20T09:00:00Z",
  last_used_at: healthyAt,
};

/** The answers by path, for `playBack(page, fleet)`. */
export const fleet = {
  "/info": { ...recorded.info, capabilities: ["fleet"], writes_enabled: true },
  "/stations": { items: [healthy, silent], next_cursor: null },
  [`/stations/${healthy.id}`]: healthy,
  [`/stations/${silent.id}`]: silent,
  [`/stations/${healthy.id}/stats/detections/timeline`]: healthy.report.detection_timeline,
  [`/stations/${silent.id}/stats/detections/timeline`]: {
    bucket: "day",
    timezone: "Europe/Berlin",
    items: [],
  },
  "/alerts": { items: [silentAlert], next_cursor: null },
  "/station-tokens": { items: [healthyToken], next_cursor: null },
};

const degradedId = "01a24770-6c3f-7d52-8f1b-4a7e3d9c2b21";
const degradedAt = before(90);

/** A degraded station whose last report carried dropped reports and an explicit software version. */
export const degraded = {
  id: degradedId,
  name: "Wiese West",
  state: "degraded",
  first_report_at: "2026-11-15T07:00:00Z",
  last_report_at: degradedAt,
  silent_since: null,
  clock_offset_s: 45.0,
  alerts: { critical_count: 0, warning_count: 1 },
  report: {
    id: "01a24795-3e5f-7071-8cbd-2e3f4a5b6c88",
    sent_at: degradedAt,
    station: {
      ...recorded.station,
      id: degradedId,
      name: "Wiese West",
      timezone: "Europe/Berlin",
      software: { version: "0.11.2", api_version: "1.0.0-draft.1" },
      created_at: "2026-11-15T06:30:00Z",
    },
    status: status(1, 1, degradedAt, { critical_count: 0, warning_count: 1 }),
    microphones: [
      {
        ...(recorded.microphones.items[0] as Schemas["Microphone"]),
        id: "01a24771-7d40-7e63-902c-5b8f4e0d3c29",
        name: "Hecke Ost",
        recording: {
          state: "recording",
          last_segment_at: before(110),
          failure_reason: null,
        },
      },
    ],
    storage: recorded.storage,
    detection_timeline: {
      bucket: "day",
      timezone: "Europe/Berlin",
      items: [{ start: clock.now, detection_count: 19, species_count: 4 }],
    },
    alerts: [],
    dropped_count: 3,
  },
} satisfies FleetSchemas["FleetStation"];

/** Resolved silence alert: station reported again with 3 dropped reports. */
export const resolvedSilentAlert: FleetSchemas["FleetAlert"] = {
  id: "01a24796-4f60-7182-9dce-3f4a5b6c7d90",
  station_id: degradedId,
  code: "station.silent",
  severity: "critical",
  state: "resolved",
  subject: null,
  params: {
    last_report_at: before(6 * 3600),
    resolution: "reported",
    duration_s: 2700,
    uptime_s: 93_600,
    dropped_count: 3,
  },
  raised_at: before(5 * 3600 + 30 * 60),
  resolved_at: before(4 * 3600 + 45 * 60),
};

/** Resolved microphone stall: microphone started recording again. */
export const resolvedStalledAlert: FleetSchemas["FleetAlert"] = {
  id: "01a24797-5071-7293-aedf-4a5b6c7d8e91",
  station_id: silentId,
  code: "recording.stalled",
  severity: "critical",
  state: "resolved",
  subject: { type: "microphone", id: "01a24761-6c3f-7d52-8f1b-4a7e3d9c2b18" },
  params: {
    microphone_name: "AudioMoth USB",
    last_segment_at: before(12 * 3600),
    resolution: "recording",
    duration_s: 1200,
  },
  raised_at: before(11 * 3600 + 45 * 60),
  resolved_at: before(11 * 3600 + 25 * 60),
};

/** Resolved microphone stall: microphone was disabled / no longer expected. */
export const resolvedNotExpectedAlert: FleetSchemas["FleetAlert"] = {
  id: "01a24798-6182-73a4-bfe0-5b6c7d8e9f92",
  station_id: degradedId,
  code: "recording.stalled",
  severity: "critical",
  state: "resolved",
  subject: { type: "microphone", id: "01a24771-7d40-7e63-902c-5b8f4e0d3c29" },
  params: {
    microphone_name: "Hecke Ost",
    resolution: "not_expected",
  },
  raised_at: before(26 * 3600),
  resolved_at: before(25 * 3600),
};

/** Resolved forwarded station critical alert: condition cleared. */
export const resolvedClearedAlert: FleetSchemas["FleetAlert"] = {
  id: "01a24799-7293-74b5-c0f1-6c7d8e9fa093",
  station_id: healthy.id,
  code: "storage.critical",
  severity: "critical",
  state: "resolved",
  subject: null,
  params: {
    used_percent: 84.5,
    retention_level: "critical",
    resolution: "cleared",
    duration_s: 900,
  },
  raised_at: before(30 * 3600),
  resolved_at: before(29 * 3600 + 45 * 60),
};

/** All alerts newest first, mixing active and resolved across stations. */
export const fleetAlertHistory: FleetSchemas["FleetAlert"][] = [
  silentAlert,
  resolvedSilentAlert,
  resolvedStalledAlert,
  resolvedNotExpectedAlert,
  resolvedClearedAlert,
];

/** Realistic 64-character station token secret for phone wrapping checks. */
export const LONG_TOKEN_SECRET =
  "sft_9c1e_0123456789abcdef0123456789abcdef0123456789abcdef01234567";

/** Builds a created station-token response matching the Fleet API schema. */
export function createdLongToken(
  name: string,
  stationId: string,
): FleetSchemas["StationTokenCreated"] {
  return {
    id: "01a2479a-9000-7000-8000-000000000042",
    name,
    token_prefix: "sft_9c1e",
    station_id: stationId,
    created_at: clock.now,
    last_used_at: null,
    token: LONG_TOKEN_SECRET,
  };
}
