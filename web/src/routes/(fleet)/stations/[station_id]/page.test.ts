import { render } from "svelte/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { FleetSchemas } from "#lib/api/fleet.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";

const { STATION_ID, mockPage } = vi.hoisted(() => {
  const id = "01a24760-5b2e-7c41-9e0a-3f6d2c8b1a07";
  return {
    STATION_ID: id,
    mockPage: {
      url: new URL(`http://localhost/stations/${id}`),
      params: { station_id: id } as Record<string, string>,
    },
  };
});

const mockQueues = vi.hoisted(() => ({
  queries: [] as QueryState<unknown>[],
}));

vi.mock("$app/state", () => ({
  page: mockPage,
}));

vi.mock("$app/navigation", () => ({
  goto: vi.fn(),
}));

vi.mock("#lib/api/query.svelte.ts", async () => {
  const actual = await vi.importActual<typeof import("#lib/api/query.svelte.ts")>(
    "#lib/api/query.svelte.ts",
  );
  class TestQuery<T> extends actual.Query<T> {
    constructor(options?: { within?: number | (() => number) | null }) {
      super(options);
      const next = mockQueues.queries.shift();
      if (next !== undefined) {
        this.state = next as QueryState<T>;
      }
    }
  }
  return { ...actual, Query: TestQuery };
});

import { i18n } from "#lib/i18n/locale.svelte.ts";
import FleetStationDetailPage from "./+page.svelte";

function makeFleetStation(options: {
  missingCount: number;
  microphones?: NonNullable<FleetSchemas["FleetStation"]["report"]>["microphones"];
  recordingCount?: number;
  expectedCount?: number;
}): FleetSchemas["FleetStation"] {
  const recCount = options.recordingCount ?? 0;
  const expCount = options.expectedCount ?? 0;
  return {
    id: STATION_ID,
    name: "Meadow Bench",
    state: "degraded",
    lifecycle: "reporting",
    degraded_reasons: ["microphone_missing"],
    first_report_at: "2027-01-01T06:00:00Z",
    last_report_at: "2027-01-01T06:30:00Z",
    silent_since: null,
    clock_offset_s: 0.1,
    alerts: { critical_count: 0, warning_count: 1 },
    report: {
      id: "01a24790-1c3d-7e5f-8a9b-0c1d2e3f4a5b",
      sent_at: "2027-01-01T06:30:00Z",
      dropped_count: 0,
      station: {
        id: STATION_ID,
        name: "Meadow Bench",
        timezone: "UTC",
        language: "en",
        software: { version: "0.14.0", api_version: "1.0.0-draft.1" },
        created_at: "2027-01-01T05:00:00Z",
      },
      status: {
        state: "degraded",
        time: "2027-01-01T06:30:00Z",
        clock: { synced: true },
        uptime_s: 600,
        resources: {
          cpu_percent: 5,
          cpu_count: 4,
          memory_total_bytes: 4_000_000_000,
          memory_used_bytes: 1_000_000_000,
          temperature_c: 40,
        },
        storage: {
          total_bytes: 100_000_000,
          used_bytes: 10_000_000,
          free_bytes: 90_000_000,
          used_percent: 10,
          retention_level: "normal",
        },
        recording: {
          recording_count: recCount,
          expected_count: expCount,
          missing_count: options.missingCount,
          last_segment_at: null,
        },
        analysis: { pending_count: 0 },
        alerts: { critical_count: 0, warning_count: 1 },
        components: [],
      },
      microphones: options.microphones ?? [],
      storage: null,
      detection_timeline: null,
      alerts: [],
    },
  } as FleetSchemas["FleetStation"];
}

function renderDetail(stationDoc: FleetSchemas["FleetStation"]): string {
  mockQueues.queries = [{ kind: "ok", data: stationDoc }, { kind: "loading" }, { kind: "loading" }];
  return render(FleetStationDetailPage).body;
}

afterEach(() => {
  mockQueues.queries = [];
  i18n.locale = "en";
});

describe("Console › Station detail page missing-microphone display (mic2 R5, L6)", () => {
  it("renders degraded reason banner and missing-microphone notice in English and German", () => {
    const doc = makeFleetStation({ missingCount: 1, microphones: [] });

    i18n.locale = "en";
    const en = renderDetail(doc);
    expect(en).toContain('data-testid="fleet-detail-degraded-reasons"');
    expect(en).toContain('data-testid="fleet-detail-microphone-missing"');
    expect(en).toContain("Microphone missing");
    expect(en).toContain("Connect the microphone. Recording then starts by itself.");

    i18n.locale = "de";
    const de = renderDetail(doc);
    expect(de).toContain('data-testid="fleet-detail-degraded-reasons"');
    expect(de).toContain('data-testid="fleet-detail-microphone-missing"');
    expect(de).toContain("Mikrofon fehlt");
    expect(de).toContain("Schließe das Mikrofon an. Die Aufnahme startet dann von selbst.");
  });

  it("renders missing-microphone notice alongside a connected microphone when one of two is missing", () => {
    const doc = makeFleetStation({
      missingCount: 1,
      recordingCount: 1,
      expectedCount: 1,
      microphones: [
        {
          id: "01900000-0000-7000-8000-000000000099",
          name: "North Mic",
          model: "UltraMic",
          enabled: true,
          enrollment_state: "enrolled",
          connection_state: "connected",
          recording: { state: "recording", last_segment_at: "2027-01-01T06:29:50Z" },
        } as never,
      ],
    });

    i18n.locale = "en";
    const html = renderDetail(doc);
    expect(html).toContain('data-testid="fleet-detail-degraded-reasons"');
    expect(html).toContain('data-testid="fleet-detail-microphone-missing"');
    expect(html).toContain("North Mic");
    expect(html).toContain("Microphone missing");
  });
});
