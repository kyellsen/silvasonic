// Answers of the operations the API does not serve yet, written by hand in
// the shapes of the contract (docs/api/openapi.yaml; the types check them).
// They show that a card which is an empty state today fills in as soon as
// its operation answers. They are not recordings: no station said this.
import { clock, recorded, type Schemas } from "./api.ts";

const [first, second] = recorded.microphones.items;
const firstId = first?.id ?? "";
const secondId = second?.id ?? "";

const status: Schemas["StationStatus"] = {
  state: "degraded",
  time: clock.now,
  clock: { synced: true },
  uptime_s: 93_600,
  resources: {
    cpu_percent: 23.5,
    cpu_count: 4,
    memory_total_bytes: 8_000_000_000,
    memory_used_bytes: 2_000_000_000,
    temperature_c: 48.2,
  },
  storage: {
    total_bytes: recorded.storage.total_bytes,
    used_bytes: recorded.storage.used_bytes,
    free_bytes: recorded.storage.free_bytes,
    used_percent: recorded.storage.used_percent,
    retention_level: recorded.storage.retention_level,
  },
  recording: { recording_count: 1, expected_count: 2, last_segment_at: "2026-12-05T18:49:30Z" },
  analysis: { pending_count: 3 },
  alerts: { critical_count: 0, warning_count: 1 },
  components: [
    {
      id: `capture:${firstId}`,
      kind: "capture",
      state: "running",
      microphone_id: firstId,
      updated_at: "2026-12-05T18:49:50Z",
    },
    {
      id: `capture:${secondId}`,
      kind: "capture",
      state: "failed",
      message: "device busy",
      microphone_id: secondId,
      updated_at: "2026-12-05T18:49:50Z",
    },
    { id: "indexing", kind: "indexing", state: "running", updated_at: "2026-12-05T18:49:50Z" },
    {
      id: "birdnet",
      kind: "analysis",
      state: "running",
      message: "no_location",
      updated_at: "2026-12-05T18:49:50Z",
    },
  ],
};

const sync: Schemas["SyncStatus"] = {
  enabled: true,
  configured: true,
  target_state: "set",
  state: "idle",
  pending_count: 12,
  pending_bytes: 96_000_000,
  last_success_at: "2026-12-05T18:20:00Z",
  last_connection_error_at: "2026-12-05T17:10:00Z",
  last_error: { time: "2026-12-05T17:10:00Z", message: "connection timed out" },
  target: {
    type: "webdav",
    url: "https://archive.example.org/remote.php/dav",
    path: "stations/garden",
    username: "station",
    has_secret: true,
  },
  // A budget for the quarter, used faster than its pace allows.
  archive: {
    phase: "ahead_of_pace",
    budget_bytes: 2_500_000_000_000,
    used_bytes: 1_200_000_000_000,
    allowance_bytes: 800_000_000_000,
    budget_start: "2026-10-01",
    budget_end: "2026-12-31",
    exhausted_on: "2026-12-20",
  },
};

/** An upload that is switched off: no archive, so no queue. */
export const syncOff: Schemas["SyncStatus"] = {
  enabled: false,
  configured: false,
  target_state: "off",
  state: "disabled",
  pending_count: null,
  pending_bytes: null,
  last_success_at: null,
  last_error: null,
  target: null,
  archive: {
    phase: "none",
    budget_bytes: null,
    used_bytes: 0,
    allowance_bytes: null,
    budget_start: null,
    budget_end: null,
    exhausted_on: null,
  },
};

const [uploaded, retried] = recorded.recordings.season.items;
const uploadedId = uploaded?.id ?? "";
const retriedId = retried?.id ?? "";

/** Upload attempts, newest first: one recording went through at once, one at the second try. */
export const uploads: Schemas["Upload"][] = [
  {
    id: "00000000-0000-4000-8000-000000000003",
    recording_id: retriedId,
    attempted_at: "2026-12-05T18:20:00Z",
    remote_path: "stations/garden/2026-12-05/retried.flac",
    size_bytes: 7_681_638,
    success: true,
    error_message: null,
  },
  {
    id: "00000000-0000-4000-8000-000000000002",
    recording_id: uploadedId,
    attempted_at: "2026-12-05T18:19:40Z",
    remote_path: "stations/garden/2026-12-05/uploaded.flac",
    size_bytes: 1_018_286,
    success: true,
    error_message: null,
  },
  {
    id: "00000000-0000-4000-8000-000000000001",
    recording_id: retriedId,
    attempted_at: "2026-12-05T17:10:00Z",
    remote_path: null,
    size_bytes: 7_681_638,
    success: false,
    error_message: "connection timed out",
  },
];

/** Recordings whose audio clean-up deleted, the latest deletion first. */
export const deleted: Schemas["Recording"][] = recorded.recordings.season.items
  .slice(-2)
  .map((recording, index) => ({
    ...recording,
    raw: { ...recording.raw, available: false, audio_url: null },
    processed: null,
    deleted_at: index === 0 ? "2026-12-04T03:10:00Z" : "2026-12-04T03:00:00Z",
    deletion_reason: "retention" as const,
  }));

const coverage: Schemas["RecordingCoverage"] = {
  bucket: "hour",
  timezone: clock.timezone,
  items: [
    {
      start: "2026-12-05T17:00:00Z",
      microphone_id: firstId,
      recorded_s: 2700,
      expected_s: 3600,
      gap_count: 2,
    },
    {
      start: "2026-12-05T18:00:00Z",
      microphone_id: firstId,
      recorded_s: 2700,
      expected_s: 3000,
      gap_count: 1,
    },
  ],
};

/** The microphones of the recording, the first one recording right now. */
const microphones: Schemas["MicrophonePage"] = {
  ...recorded.microphones,
  items: recorded.microphones.items.map((microphone, index) => ({
    ...microphone,
    recording: {
      ...microphone.recording,
      state: index === 0 ? ("recording" as const) : ("failed" as const),
    },
  })),
};

/** The answers by path, for `playBack(page, reported)`. */
export const reported = {
  "/station/status": status,
  "/sync": sync,
  "/stats/recordings/coverage": coverage,
  "/microphones": microphones,
};

// gw1: Overview new species & analysis backlog
const GW1_ANIMAL_CATEGORIES = new Set<string>([
  "bird",
  "bat",
  "mammal",
  "amphibian",
  "reptile",
  "fish",
  "insect",
  "arachnid",
]);

const gw1RecordedAnimals: Schemas["Species"][] = recorded.species.season.items
  .filter((item) => GW1_ANIMAL_CATEGORIES.has(item.category))
  .sort(
    (a, b) =>
      Date.parse(b.stats?.first_ever_detected_at ?? "") -
      Date.parse(a.stats?.first_ever_detected_at ?? ""),
  );

/**
 * Recorded animal species split into three pages of two (newest first by
 * `first_ever_detected_at`): the first three are new in the 2026 season, the
 * remaining three returned from 2025.
 */
const gw1MixedSpecies: Schemas["Species"][] = gw1RecordedAnimals.map((item, index) => {
  if (index < 3) return item;
  const prior =
    index === 3
      ? "2025-04-12T07:15:00Z"
      : index === 4
        ? "2025-04-10T06:00:00Z"
        : "2025-03-01T05:30:00Z";
  return {
    ...item,
    stats: {
      detection_count: item.stats?.detection_count ?? 1,
      first_detected_at: item.stats?.first_detected_at ?? null,
      last_detected_at: item.stats?.last_detected_at ?? null,
      max_confidence: item.stats?.max_confidence ?? null,
      first_ever_detected_at: prior,
    },
  };
});

export const gw1SeasonMixedSpecies: Schemas["Species"][] = gw1MixedSpecies;

export const gw1SeasonNewSpeciesPages: Record<string, Schemas["SpeciesPage"]> = {
  first: { items: gw1MixedSpecies.slice(0, 2), next_cursor: "gw1-p2" },
  "gw1-p2": { items: gw1MixedSpecies.slice(2, 4), next_cursor: "gw1-p3" },
  "gw1-p3": { items: gw1MixedSpecies.slice(4), next_cursor: null },
};

export const gw1SeasonNewSpeciesSummary: Schemas["StatsSummary"] = {
  ...recorded.summary.season,
  species_count: gw1MixedSpecies.length,
  new_species_count: 3,
};

export const gw1AnalysisModules: Schemas["ModulePage"] = {
  items: [
    {
      id: "birdnet",
      category: "analysis",
      available: true,
      enabled: true,
      state: "running",
      message: null,
      activity: { pending_count: 3, processed_count: 140, error_count: 0 },
      updated_at: "2026-12-05T18:40:00Z",
    },
    {
      id: "bats",
      category: "analysis",
      available: true,
      enabled: false,
      state: "disabled",
      message: null,
      activity: { pending_count: 0 },
      updated_at: "2026-12-05T08:00:00Z",
    },
    {
      id: "cloud_sync",
      category: "sync",
      available: true,
      enabled: true,
      state: "running",
      message: null,
      activity: { pending_count: 12 },
      updated_at: "2026-12-05T18:40:00Z",
    },
  ],
  next_cursor: null,
};

export const gw1AnalysisModulesAllOff: Schemas["ModulePage"] = {
  items: [
    {
      id: "birdnet",
      category: "analysis",
      available: true,
      enabled: false,
      state: "disabled",
      message: null,
      activity: {},
      updated_at: "2026-12-05T08:00:00Z",
    },
    {
      id: "bats",
      category: "analysis",
      available: true,
      enabled: false,
      state: "disabled",
      message: null,
      activity: {},
      updated_at: "2026-12-05T08:00:00Z",
    },
  ],
  next_cursor: null,
};

export const gw1AnalysisStatusIdle: Schemas["StationStatus"] = {
  ...status,
  state: "ok",
  analysis: { pending_count: 0 },
  alerts: { critical_count: 0, warning_count: 0 },
};

export const gw1AnalysisStatusAllOff: Schemas["StationStatus"] = {
  ...status,
  state: "ok",
  analysis: { pending_count: 0 },
  alerts: { critical_count: 0, warning_count: 0 },
  components: [
    ...status.components.filter((component) => component.kind !== "analysis"),
    {
      id: "birdnet",
      kind: "analysis",
      state: "stopped",
      updated_at: "2026-12-05T18:49:50Z",
    },
    {
      id: "bats",
      kind: "analysis",
      state: "stopped",
      updated_at: "2026-12-05T18:49:50Z",
    },
  ],
};

export const gw1AnalysisStatusFailed: Schemas["StationStatus"] = {
  ...status,
  state: "degraded",
  analysis: { pending_count: 14 },
  components: [
    ...status.components.filter((component) => component.kind !== "analysis"),
    {
      id: "birdnet",
      kind: "analysis",
      state: "failed",
      message: "no_heartbeat",
      updated_at: "2026-12-05T18:49:50Z",
    },
  ],
};

export const gw1AnalysisLaggingAlerts: Schemas["AlertPage"] = {
  items: [
    {
      id: "270c9a53-e930-52cb-b2eb-994272c73c01",
      code: "analysis.lagging",
      severity: "warning",
      state: "active",
      subject: { type: "module", id: "birdnet" },
      params: { oldest_waiting_at: "2026-12-05T06:00:00Z", lagging_count: 9 },
      raised_at: "2026-12-05T18:00:00Z",
    },
  ],
  next_cursor: null,
};

export const gw1AnalysisStalledAlerts: Schemas["AlertPage"] = {
  items: [
    {
      id: "270c9a53-e930-52cb-b2eb-994272c73c02",
      code: "analysis.stalled",
      severity: "warning",
      state: "active",
      subject: { type: "module", id: "birdnet" },
      params: {
        oldest_waiting_at: "2026-12-05T18:00:00Z",
        last_finished_at: "2026-12-05T17:45:00Z",
      },
      raised_at: "2026-12-05T18:15:00Z",
    },
  ],
  next_cursor: null,
};

// gw2 — Statistics by microphone and by confidence
/** Ten confidence bands (0.0..1.0) in contract shape for `/stats/detections/confidence`. */
export const statsConfidence: Schemas["DetectionConfidence"] = {
  items: Array.from({ length: 10 }, (_, band) => ({
    confidence_from: band / 10,
    confidence_to: (band + 1) / 10,
    detection_count: band >= 6 ? (10 - band) * 5 : 0,
  })),
};

/** Two microphones with invented names for statistics filter specs (ids match recorded data). */
export const statsMicrophones: Schemas["MicrophonePage"] = {
  items: [
    {
      ...(recorded.microphones.items[0] as Schemas["Microphone"]),
      name: "Meadow North",
    },
    {
      ...(recorded.microphones.items[1] as Schemas["Microphone"]),
      name: "Ridge South",
    },
  ],
  next_cursor: null,
};

// gw3 — Station details and diagnostics
/** Microphone profiles for R2: one built-in in use, one custom unused. */
export const microphoneProfiles: Schemas["MicrophoneProfile"][] = [
  {
    slug: "ultramic_384_evo",
    name: "UltraMic 384K EVO",
    description: "Ultrasonic USB microphone for full-spectrum bat and bird capture.",
    manufacturer: "Dodotronic",
    model: "UltraMic 384K EVO",
    built_in: true,
    in_use: true,
    audio: {
      sample_rate_hz: 384_000,
      channels: 1,
      capture_channels: null,
      sample_format: "S16LE",
      match: {
        usb_vendor_id: "0869",
        usb_product_id: "0389",
        alsa_name_contains: "UltraMic384K",
      },
    },
    processing: {
      gain_db: 6,
      chunk_frames: 4096,
      highpass_filter_hz: 200,
    },
    stream: {
      raw_enabled: true,
      processed_enabled: true,
      live_stream_enabled: false,
      segment_duration_s: 15,
      format: "flac",
    },
  },
  {
    slug: "meadow_custom",
    name: "Meadow Custom",
    description: "Custom audible profile for open-meadow dawn recording.",
    manufacturer: null,
    model: null,
    built_in: false,
    in_use: false,
    audio: {
      sample_rate_hz: 48_000,
      channels: 1,
      capture_channels: 2,
      sample_format: "S24LE",
      match: null,
    },
    processing: {
      gain_db: 0,
      chunk_frames: 2048,
      highpass_filter_hz: null,
    },
    stream: {
      raw_enabled: true,
      processed_enabled: false,
      live_stream_enabled: false,
      segment_duration_s: 60,
      format: "wav",
    },
  },
];

/** Detections for R1: bird with settings + unknown field, bat with pass/clip window, and empty details. */
export const stationDetailDetections: Schemas["Detection"][] = [
  {
    id: "00000000-0000-4000-8000-000000000301",
    recording_id: uploadedId || "00000000-0000-4000-8000-000000000399",
    microphone_id: firstId,
    analyzer: "birdnet",
    species_id: "turdus-merula",
    scientific_name: "Turdus merula",
    common_name: "Eurasian Blackbird",
    started_at: "2026-12-05T18:10:00Z",
    ended_at: "2026-12-05T18:10:03Z",
    offset_s: 3,
    confidence: 0.91,
    clock_synced: true,
    clip_url: null,
    model_version: "v2.4",
    details: {
      model_version: "v2.4",
      sensitivity: 1.25,
      overlap_s: 1.5,
      min_confidence: 0.65,
      location_filter_active: true,
      geo_model_id: "birdnet-meta-2.4",
      lat: 0.1234,
      lon: 0.5678,
      week: 20,
      custom_band_hz: 4500,
    },
    review: {
      state: "unreviewed",
      corrected_species_id: null,
      note: null,
      reviewed_at: null,
      reviewed_by: null,
    },
  },
  {
    id: "00000000-0000-4000-8000-000000000302",
    recording_id: uploadedId || "00000000-0000-4000-8000-000000000399",
    microphone_id: firstId,
    analyzer: "bats",
    species_id: "pipistrellus-pipistrellus",
    scientific_name: "Pipistrellus pipistrellus",
    common_name: "Common Pipistrelle",
    started_at: "2026-12-05T18:05:00Z",
    ended_at: "2026-12-05T18:05:04Z",
    offset_s: 1.25,
    confidence: 0.86,
    clock_synced: true,
    clip_url: null,
    model_version: "0.21",
    details: {
      min_confidence: 0.5,
      window_count: 5,
      mean_confidence: 0.78,
      clip_start_s: 1.25,
      clip_end_s: 2.75,
    },
    review: {
      state: "unreviewed",
      corrected_species_id: null,
      note: null,
      reviewed_at: null,
      reviewed_by: null,
    },
  },
  {
    id: "00000000-0000-4000-8000-000000000303",
    recording_id: uploadedId || "00000000-0000-4000-8000-000000000399",
    microphone_id: firstId,
    analyzer: "birdnet",
    species_id: "erithacus-rubecula",
    scientific_name: "Erithacus rubecula",
    common_name: "European Robin",
    started_at: "2026-12-05T18:01:00Z",
    ended_at: "2026-12-05T18:01:03Z",
    offset_s: 0,
    confidence: 0.77,
    clock_synced: true,
    clip_url: null,
    model_version: "v2.4",
    details: {},
    review: {
      state: "unreviewed",
      corrected_species_id: null,
      note: null,
      reviewed_at: null,
      reviewed_by: null,
    },
  },
];

/** Microphones for R3: enrolled connected, enrolled disconnected, and one pending enrollment. */
export const microphonesWithPending: Schemas["Microphone"][] = [
  ...(first
    ? [{ ...first, connection_state: "connected" as const, enrollment_state: "enrolled" as const }]
    : []),
  ...(second
    ? [
        {
          ...second,
          connection_state: "disconnected" as const,
          enrollment_state: "enrolled" as const,
        },
      ]
    : []),
  {
    id: "00000000-0000-4000-8000-000000000310",
    hardware_id: "1209-0001-north-1",
    name: "North Ridge USB",
    model: "North Ridge USB",
    serial_number: "NR-0001",
    connection_state: "connected",
    first_seen_at: "2026-12-05T18:30:00Z",
    last_seen_at: "2026-12-05T18:49:00Z",
    enrollment_state: "pending",
    enabled: false,
    profile_slug: null,
    capture: null,
    recording: { state: "stopped", last_segment_at: null, failure_reason: null },
    hardware: {},
  },
];

/** Log lines for R4, newest first, spanning within 1h and within 24h with structured fields. */
export const structuredLogs: Schemas["LogLine"][] = [
  {
    time: "2026-12-05T18:45:00Z",
    component_id: "birdnet",
    level: "warning",
    message: "Analysis timeout on segment",
    fields: {
      service: "birdnet",
      container_name: "silvasonic-birdnet",
      segment: "20261205_184500.flac",
      retries: 2,
    },
  },
  {
    time: "2026-12-05T18:10:00Z",
    component_id: "bats",
    level: "error",
    message: "Bat trigger overflow",
    fields: {
      service: "bats",
      truncated: true,
    },
  },
  {
    time: "2026-12-05T15:30:00Z",
    component_id: "recorder:usb-1",
    level: "info",
    message: "Recorder segment rotated",
    fields: {
      service: "recorder",
      instance_id: "usb-1",
    },
  },
];

/** Upload attempts for R5, newest first, spanning 1h, 24h and older than 24h relative to clock.now. */
export const periodUploads: Schemas["Upload"][] = [
  {
    id: "00000000-0000-4000-8000-000000000321",
    recording_id: retriedId,
    attempted_at: "2026-12-05T18:20:00Z",
    remote_path: "stations/meadow/2026-12-05/recent-ok.flac",
    size_bytes: 7_681_638,
    success: true,
    error_message: null,
  },
  {
    id: "00000000-0000-4000-8000-000000000322",
    recording_id: retriedId,
    attempted_at: "2026-12-05T18:05:00Z",
    remote_path: null,
    size_bytes: 7_681_638,
    success: false,
    error_message: "connection timed out",
  },
  {
    id: "00000000-0000-4000-8000-000000000323",
    recording_id: uploadedId,
    attempted_at: "2026-12-05T10:15:00Z",
    remote_path: null,
    size_bytes: 1_018_286,
    success: false,
    error_message: "remote busy",
  },
  {
    id: "00000000-0000-4000-8000-000000000324",
    recording_id: uploadedId,
    attempted_at: "2026-12-03T09:00:00Z",
    remote_path: "stations/meadow/2026-12-03/archive.flac",
    size_bytes: 1_018_286,
    success: true,
    error_message: null,
  },
];
