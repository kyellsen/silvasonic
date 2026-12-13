import { render } from "svelte/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";

const mockProfiles = vi.hoisted(() => ({
  next: null as QueryState<Schemas["MicrophoneProfilePage"]> | null,
}));

vi.mock("#lib/api/query.svelte.ts", async () => {
  const actual = await vi.importActual<typeof import("#lib/api/query.svelte.ts")>(
    "#lib/api/query.svelte.ts",
  );
  class TestQuery<T> extends actual.Query<T> {
    constructor(options?: { within?: number | (() => number) | null }) {
      super(options);
      if (mockProfiles.next !== null) {
        this.state = mockProfiles.next as QueryState<T>;
        mockProfiles.next = null;
      }
    }
  }
  return { ...actual, Query: TestQuery };
});

import { station } from "#lib/shell/station.svelte.ts";
import MicrophoneDetails from "./MicrophoneDetails.svelte";

const MIC: Schemas["Microphone"] = {
  id: "00000000-0000-4000-8000-000000000101",
  hardware_id: "0869-0389-1",
  name: "Meadow North",
  model: "UltraMic 384K EVO",
  serial_number: "UM-001",
  connection_state: "connected",
  first_seen_at: "2026-12-01T08:00:00Z",
  last_seen_at: "2026-12-05T18:49:00Z",
  enrollment_state: "enrolled",
  enabled: true,
  profile_slug: "ultramic_384_evo",
  capture: null,
  recording: { state: "recording", last_segment_at: "2026-12-05T18:49:00Z", failure_reason: null },
  hardware: {},
};

const PROFILE: Schemas["MicrophoneProfile"] = {
  slug: "ultramic_384_evo",
  name: "UltraMic 384K EVO",
  description: "Full-spectrum ultrasonic USB microphone.",
  manufacturer: "Dodotronic",
  model: "UltraMic 384K EVO",
  built_in: true,
  in_use: true,
  audio: {
    sample_rate_hz: 384_000,
    channels: 1,
    capture_channels: 1,
    sample_format: "S16LE",
    match: null,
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
};

afterEach(() => {
  mockProfiles.next = null;
  station.info.state = { kind: "loading" };
  station.microphones.state = { kind: "loading" };
});

describe("MicrophoneDetails profile facts", () => {
  it("renders profile facts without a second profile selector when editable", () => {
    station.info.state = {
      kind: "ok",
      data: {
        api_version: "1.0.0-draft.1",
        software_version: "0.11.0",
        setup_required: false,
        auth_methods: [],
        capabilities: ["birdnet"],
        writes_enabled: true,
      },
    };
    station.microphones.state = {
      kind: "ok",
      data: { items: [MIC], next_cursor: null },
    };
    mockProfiles.next = {
      kind: "ok",
      data: { items: [PROFILE], next_cursor: null },
    };

    const html = render(MicrophoneDetails, { props: { microphone: MIC } }).body;
    expect(html).toContain('data-testid="profile-facts"');
    expect(html).toContain("UltraMic 384K EVO");
    expect(html).not.toContain('data-testid="profile-browser-toggle"');
    expect(html).not.toContain('data-testid="profile-browser-select"');
  });

  it("renders an unknown profile's slug and notice inside the microphone inspector", () => {
    const unknownMic: Schemas["Microphone"] = { ...MIC, profile_slug: "removed_profile" };
    station.microphones.state = {
      kind: "ok",
      data: { items: [unknownMic], next_cursor: null },
    };
    mockProfiles.next = {
      kind: "ok",
      data: { items: [PROFILE], next_cursor: null },
    };

    const html = render(MicrophoneDetails, { props: { microphone: unknownMic } }).body;
    expect(html).toContain('data-profile-state="unknown"');
    expect(html).toContain("removed_profile");
    expect(html).toContain('data-testid="profile-unknown"');
  });
});
