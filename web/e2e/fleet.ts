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
  lifecycle: "reporting",
  group: null,
  prepared_at: null,
  registered_name: null,
  previous_board_serial: null,
  board_serial_changed_at: null,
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
        {
          start: before(24 * 3600),
          detection_count: 318,
          species_count: 14,
          categories: [
            { category: "bird", record_type: "species", detection_count: 290, species_count: 11 },
            { category: "bat", record_type: "species", detection_count: 18, species_count: 3 },
            {
              category: "environment",
              record_type: "sound_class",
              detection_count: 10,
              species_count: 2,
            },
          ],
        },
        {
          start: clock.now,
          detection_count: 47,
          species_count: 6,
          categories: [
            { category: "bird", record_type: "species", detection_count: 42, species_count: 5 },
            { category: "amphibian", record_type: "species", detection_count: 3, species_count: 1 },
            { category: "human", record_type: "sound_class", detection_count: 2, species_count: 1 },
          ],
        },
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
  lifecycle: "reporting",
  group: null,
  prepared_at: null,
  registered_name: null,
  previous_board_serial: null,
  board_serial_changed_at: null,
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
  lifecycle: "reporting",
  group: null,
  prepared_at: null,
  registered_name: null,
  previous_board_serial: null,
  board_serial_changed_at: null,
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

// ---------------------------------------------------------------------------
// Station lifecycle fixtures (ADR-0057 §2.7): bench (unreported and reported),
// on the way (`delivered`), retired (`retired`), and `station.duplicate` alert.
// Every object is checked strictly against `FleetSchemas` with no casts.
// ---------------------------------------------------------------------------

const benchUnreportedId = "01a24780-1000-7000-8000-000000000001";

/** A registered bench station that has not reported yet (oldest registered). */
export const benchUnreported = {
  id: benchUnreportedId,
  name: "Heide 01",
  state: "pending",
  degraded_reasons: [],
  first_report_at: null,
  last_report_at: null,
  silent_since: null,
  clock_offset_s: null,
  alerts: { critical_count: 0, warning_count: 0 },
  lifecycle: "prepared",
  group: "heide",
  prepared_at: before(48 * 3600),
  registered_name: "Heide 01",
  previous_board_serial: null,
  board_serial_changed_at: null,
  report: null,
} satisfies FleetSchemas["FleetStation"];

const benchReportedId = "01a24780-1000-7000-8000-000000000002";
const benchReportedAt = before(2 * 60);
const benchMicId = "01a24781-1000-7000-8000-000000000002";

/**
 * A bench station that reported with the default station name while carrying a
 * distinct label name (`registered_name`), an A/B slot, and a stalled mic.
 */
export const benchReported = {
  id: benchReportedId,
  name: "Silvasonic Station",
  state: "ok",
  degraded_reasons: [],
  first_report_at: before(6 * 3600),
  last_report_at: benchReportedAt,
  silent_since: null,
  clock_offset_s: 0.3,
  alerts: { critical_count: 0, warning_count: 0 },
  lifecycle: "prepared",
  group: "heide",
  prepared_at: before(12 * 3600),
  registered_name: "Heide 02",
  previous_board_serial: null,
  board_serial_changed_at: null,
  report: {
    id: "01a24782-1000-7000-8000-000000000002",
    sent_at: benchReportedAt,
    station: {
      ...recorded.station,
      id: benchReportedId,
      name: "Silvasonic Station",
      timezone: "Europe/Berlin",
      software: {
        version: "0.11.4",
        api_version: "1.0.0-draft.1",
        slot: { booted: "b", accepted: true },
      },
      created_at: before(12 * 3600),
    },
    status: status(1, 1, benchReportedAt, { critical_count: 0, warning_count: 0 }),
    microphones: [
      {
        ...(recorded.microphones.items[0] as Schemas["Microphone"]),
        id: benchMicId,
        name: "Bench Mic",
        recording: {
          state: "recording",
          last_segment_at: before(30 * 60 + 10),
          failure_reason: null,
        },
      },
    ],
    storage: recorded.storage,
    detection_timeline: {
      bucket: "day",
      timezone: "Europe/Berlin",
      items: [],
    },
    alerts: [],
    dropped_count: 0,
  },
} satisfies FleetSchemas["FleetStation"];

/** A bench station with an incomplete microphone count and an open critical alert. */
export const benchTroubled = {
  ...benchReported,
  id: "01a24780-1000-7000-8000-000000000003",
  registered_name: "Heide 03",
  state: "error",
  alerts: { critical_count: 1, warning_count: 0 },
  prepared_at: before(4 * 3600),
  report: {
    ...benchReported.report,
    id: "01a24782-1000-7000-8000-000000000003",
    station: {
      ...benchReported.report.station,
      id: "01a24780-1000-7000-8000-000000000003",
    },
    status: status(1, 2, benchReportedAt, { critical_count: 1, warning_count: 0 }),
  },
} satisfies FleetSchemas["FleetStation"];

const deliveredId = "01a24780-1000-7000-8000-000000000004";
const deliveredLastBenchAt = before(2 * 3600);

/** A station marked as delivered and on its way to the field. */
export const deliveredStation = {
  id: deliveredId,
  name: "Silvasonic Station",
  state: "ok",
  degraded_reasons: [],
  first_report_at: before(24 * 3600),
  last_report_at: deliveredLastBenchAt,
  silent_since: null,
  clock_offset_s: 0.1,
  alerts: { critical_count: 0, warning_count: 0 },
  lifecycle: "delivered",
  group: "moor",
  prepared_at: before(36 * 3600),
  registered_name: "Moor 01",
  previous_board_serial: null,
  board_serial_changed_at: null,
  report: {
    ...benchReported.report,
    id: "01a24782-1000-7000-8000-000000000004",
    sent_at: deliveredLastBenchAt,
    station: {
      ...benchReported.report.station,
      id: deliveredId,
      name: "Silvasonic Station",
    },
  },
} satisfies FleetSchemas["FleetStation"];

const retiredId = "01a24780-1000-7000-8000-000000000005";
const retiredLastAt = before(72 * 3600);

/** A retired station whose last report was `ok` and which once changed boards. */
export const retiredStation = {
  id: retiredId,
  name: "Wald Alt",
  state: "ok",
  degraded_reasons: [],
  first_report_at: "2026-10-01T08:00:00Z",
  last_report_at: retiredLastAt,
  silent_since: null,
  clock_offset_s: 0.2,
  alerts: { critical_count: 0, warning_count: 0 },
  lifecycle: "retired",
  group: "moor",
  prepared_at: "2026-09-30T10:00:00Z",
  registered_name: "Wald Alt",
  previous_board_serial: "10000000abcd1234",
  board_serial_changed_at: "2026-11-10T14:20:00Z",
  report: {
    ...healthy.report,
    id: "01a24782-1000-7000-8000-000000000005",
    sent_at: retiredLastAt,
    station: {
      ...healthy.report.station,
      id: retiredId,
      name: "Wald Alt",
      timezone: "Europe/Berlin",
    },
  },
} satisfies FleetSchemas["FleetStation"];

/** A bench station switched off for three weeks: server keeps `state: "ok"` (L4). */
const benchSwitchedOffId = "01a24780-1000-7000-8000-000000000006";
const benchSwitchedOffAt = before(21 * 24 * 3600);
export const benchSwitchedOff = {
  ...benchReported,
  id: benchSwitchedOffId,
  name: "Heide Alt",
  registered_name: "Heide Alt",
  state: "ok",
  first_report_at: before(22 * 24 * 3600),
  last_report_at: benchSwitchedOffAt,
  prepared_at: before(22 * 24 * 3600),
  report: {
    ...benchReported.report,
    id: "01a24782-1000-7000-8000-000000000006",
    sent_at: benchSwitchedOffAt,
    station: {
      ...benchReported.report.station,
      id: benchSwitchedOffId,
      name: "Heide Alt",
    },
    status: status(1, 1, benchSwitchedOffAt, { critical_count: 0, warning_count: 0 }),
  },
} satisfies FleetSchemas["FleetStation"];

/** A station retired before it ever sent a report (L2). */
export const retiredUnreported = {
  ...benchUnreported,
  id: "01a24780-1000-7000-8000-000000000007",
  name: "Heide Nie",
  registered_name: "Heide Nie",
  lifecycle: "retired",
  group: "heide",
} satisfies FleetSchemas["FleetStation"];

/** Active `station.duplicate` alert reporting two board serials under one station identity. */
export const duplicateAlert = {
  id: "01a24783-1000-7000-8000-000000000001",
  station_id: healthy.id,
  code: "station.duplicate",
  severity: "critical",
  state: "active",
  subject: null,
  params: {
    board_serial: "10000000aaaa1111",
    previous_board_serial: "10000000bbbb2222",
    duplicate_seen_at: before(600),
  },
  raised_at: before(900),
} satisfies FleetSchemas["FleetAlert"];

/** Active critical alert on a `prepared` bench station (shown in Console, not sent out). */
export const benchStallAlert = {
  id: "01a24783-1000-7000-8000-000000000002",
  station_id: benchTroubled.id,
  code: "recording.stalled",
  severity: "critical",
  state: "active",
  subject: { type: "microphone", id: benchMicId },
  params: {
    microphone_name: "Bench Mic",
    last_segment_at: before(1800),
  },
  raised_at: before(1500),
} satisfies FleetSchemas["FleetAlert"];
