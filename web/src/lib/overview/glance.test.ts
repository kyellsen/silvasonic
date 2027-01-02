import { render } from "svelte/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";

const mockPage = vi.hoisted(() => ({
  url: new URL("http://localhost/?range=season&analyzer=birdnet"),
}));

vi.mock("$app/state", () => ({
  page: mockPage,
}));

import { station } from "#lib/shell/station.svelte.ts";
import Glance from "./Glance.svelte";

const SUMMARY: QueryState<Schemas["StatsSummary"]> = {
  kind: "ok",
  data: {
    from: "2026-02-28T23:00:00Z",
    to: "2026-12-05T23:00:00Z",
    recording_count: 100,
    recorded_duration_s: 3600,
    detection_count: 42,
    species_count: 12,
    new_species_count: 4,
  },
};

const STORAGE: QueryState<Schemas["Storage"]> = {
  kind: "ok",
  data: {
    total_bytes: 100_000_000,
    used_bytes: 20_000_000,
    free_bytes: 80_000_000,
    used_percent: 20,
    retention_level: "normal",
    thresholds: { warning_percent: 70, critical_percent: 85, emergency_percent: 95 },
    breakdown: {
      recordings_raw_bytes: 10_000_000,
      recordings_processed_bytes: 5_000_000,
      clips_bytes: 1_000_000,
      other_bytes: 4_000_000,
    },
    held_for_archive_bytes: 0,
    oldest_recording_at: null,
    growth_bytes_per_day: null,
    days_until_cleanup: null,
  },
};

function statusOf(
  pendingCount: number,
  components: Schemas["ComponentStatus"][],
): Schemas["StationStatus"] {
  return {
    state: "ok",
    time: "2026-12-05T18:50:00Z",
    clock: { synced: true },
    uptime_s: 3600,
    resources: {
      cpu_percent: 12,
      cpu_count: 4,
      memory_total_bytes: 8_000_000_000,
      memory_used_bytes: 2_000_000_000,
      temperature_c: 45,
    },
    storage: {
      total_bytes: 100_000_000,
      used_bytes: 20_000_000,
      free_bytes: 80_000_000,
      used_percent: 20,
      retention_level: "normal",
    },
    recording: { recording_count: 1, expected_count: 1, last_segment_at: null },
    analysis: { pending_count: pendingCount },
    alerts: { critical_count: 0, warning_count: 0 },
    components,
  };
}

afterEach(() => {
  station.status.state = { kind: "loading" };
  station.sync.state = { kind: "loading" };
  station.alerts.state = { kind: "loading" };
  mockPage.url = new URL("http://localhost/?range=season&analyzer=birdnet");
});

describe("Glance", () => {
  it("links the new-species count to the species grid with the same period and analyzer", () => {
    station.status.state = {
      kind: "ok",
      data: statusOf(0, [
        {
          id: "birdnet",
          kind: "analysis",
          state: "running",
          updated_at: "2026-12-05T18:49:50Z",
        },
      ]),
    };

    const { body } = render(Glance, {
      props: {
        summary: SUMMARY,
        storage: STORAGE,
        analysisModules: { kind: "unavailable" },
        analysisAlerts: { kind: "unavailable" },
      },
    });

    expect(body).toContain(
      'href="/discover/species?range=season&amp;analyzer=birdnet&amp;order=first&amp;new=1"',
    );
    expect(body).toContain('data-testid="new-species-link"');
    expect(body).toContain("New:");

    // Includes all seven `tile-*` testids in display order (four Now tiles before three range tiles).
    const tileTestIds = [...body.matchAll(/data-testid="(tile-[^"]+)"/g)]
      .map((match) => match[1])
      .filter((id) => !id?.endsWith("-label"));
    expect(tileTestIds).toEqual([
      "tile-recording",
      "tile-storage",
      "tile-upload",
      "tile-analysis",
      "tile-detections",
      "tile-species",
      "tile-recorded",
    ]);
  });

  it("renders the Analysis tile with total, per-analyzer counts, off state and link to Modules", () => {
    mockPage.url = new URL("http://localhost/?range=7d");
    station.status.state = {
      kind: "ok",
      data: statusOf(5, [
        {
          id: "birdnet",
          kind: "analysis",
          state: "running",
          updated_at: "2026-12-05T18:49:50Z",
        },
        {
          id: "bats",
          kind: "analysis",
          state: "stopped",
          updated_at: "2026-12-05T18:49:50Z",
        },
      ]),
    };

    const modules: QueryState<Schemas["ModulePage"]> = {
      kind: "ok",
      data: {
        items: [
          {
            id: "birdnet",
            category: "analysis",
            available: true,
            enabled: true,
            state: "running",
            message: null,
            activity: { pending_count: 5 },
            updated_at: "2026-12-05T18:00:00Z",
          },
          {
            id: "bats",
            category: "analysis",
            available: true,
            enabled: false,
            state: "disabled",
            message: null,
            activity: {},
            updated_at: "2026-12-05T18:00:00Z",
          },
        ],
        next_cursor: null,
      },
    };

    const { body } = render(Glance, {
      props: {
        summary: SUMMARY,
        storage: STORAGE,
        analysisModules: modules,
        analysisAlerts: { kind: "ok", data: { items: [], next_cursor: null } },
      },
    });

    expect(body).toContain('data-testid="tile-analysis"');
    expect(body).toContain('href="/station/modules?range=7d"');
    expect(body).toContain('data-tile-state="ok"');
    expect(body).toContain("Recordings waiting");
    expect(body).toContain("BirdNET: 5 waiting");
    expect(body).toContain("BatDetect: Off");
    expect(body).not.toContain("BatDetect: 0 waiting");
  });

  it("says Nothing waiting when 0 recordings wait and marks lagging analysis warning", () => {
    station.status.state = {
      kind: "ok",
      data: statusOf(0, [
        {
          id: "birdnet",
          kind: "analysis",
          state: "running",
          updated_at: "2026-12-05T18:49:50Z",
        },
      ]),
    };

    const nothingWaiting = render(Glance, {
      props: {
        summary: SUMMARY,
        storage: STORAGE,
        analysisModules: { kind: "unavailable" },
        analysisAlerts: { kind: "ok", data: { items: [], next_cursor: null } },
      },
    }).body;
    expect(nothingWaiting).toContain("Nothing waiting");

    const lagging = render(Glance, {
      props: {
        summary: SUMMARY,
        storage: STORAGE,
        analysisModules: { kind: "unavailable" },
        analysisAlerts: {
          kind: "ok",
          data: {
            items: [
              {
                id: "00000000-0000-4000-8000-000000000011",
                code: "analysis.lagging",
                severity: "warning",
                state: "active",
                subject: { type: "module", id: "birdnet" },
                params: {},
                raised_at: "2026-12-05T18:20:00Z",
              },
            ],
            next_cursor: null,
          },
        },
      },
    }).body;
    expect(lagging).toContain('data-tile-state="warning"');
    expect(lagging).toContain("Lagging");
  });

  it("reads active analysis alerts from shared station.alerts without an override prop", () => {
    station.status.state = {
      kind: "ok",
      data: statusOf(2, [
        {
          id: "birdnet",
          kind: "analysis",
          state: "running",
          updated_at: "2026-12-05T18:49:50Z",
        },
      ]),
    };
    station.alerts.state = {
      kind: "ok",
      data: {
        items: [
          {
            id: "00000000-0000-4000-8000-000000000012",
            code: "analysis.stalled",
            severity: "warning",
            state: "active",
            subject: { type: "module", id: "birdnet" },
            params: {},
            raised_at: "2026-12-05T18:20:00Z",
          },
        ],
        next_cursor: null,
      },
    };

    const { body } = render(Glance, {
      props: {
        summary: SUMMARY,
        storage: STORAGE,
        analysisModules: { kind: "unavailable" },
      },
    });
    expect(body).toContain('data-testid="tile-analysis"');
    expect(body).toContain('data-tile-state="warning"');
    expect(body).toContain("Stalled");
  });

  it("shows plain-word missing-microphone notice and action in English and German (mic2 R5)", async () => {
    const { i18n } = await import("#lib/i18n/locale.svelte.ts");
    const previous = i18n.locale;
    try {
      const missingOne = statusOf(0, []);
      missingOne.state = "degraded";
      missingOne.recording = {
        recording_count: 0,
        expected_count: 0,
        missing_count: 1,
        last_segment_at: null,
      };
      station.status.state = { kind: "ok", data: missingOne };

      i18n.locale = "en";
      const enBody = render(Glance, {
        props: {
          summary: SUMMARY,
          storage: STORAGE,
          analysisModules: { kind: "unavailable" },
          analysisAlerts: { kind: "unavailable" },
        },
      }).body;
      expect(enBody).toContain('data-tile-state="warning"');
      expect(enBody).toContain("Microphone missing");
      expect(enBody).toContain("Connect the microphone. Recording then starts by itself.");

      i18n.locale = "de";
      const deBody = render(Glance, {
        props: {
          summary: SUMMARY,
          storage: STORAGE,
          analysisModules: { kind: "unavailable" },
          analysisAlerts: { kind: "unavailable" },
        },
      }).body;
      expect(deBody).toContain("Mikrofon fehlt");
      expect(deBody).toContain("Schließe das Mikrofon an. Die Aufnahme startet dann von selbst.");

      // Two missing microphones show the count.
      missingOne.recording = {
        recording_count: 0,
        expected_count: 0,
        missing_count: 2,
        last_segment_at: null,
      };
      i18n.locale = "en";
      const enMany = render(Glance, {
        props: {
          summary: SUMMARY,
          storage: STORAGE,
          analysisModules: { kind: "unavailable" },
          analysisAlerts: { kind: "unavailable" },
        },
      }).body;
      expect(enMany).toContain("2 microphones missing");
    } finally {
      i18n.locale = previous;
    }
  });
});
