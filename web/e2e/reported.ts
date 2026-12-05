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
  last_error: null,
  target: null,
};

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
