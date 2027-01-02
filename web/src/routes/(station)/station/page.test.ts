import { render } from "svelte/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Schemas } from "#lib/api/client.ts";

const mockPage = vi.hoisted(() => ({
  url: new URL("http://localhost/station"),
  pathname: "/station",
}));

vi.mock("$app/state", () => ({
  page: mockPage,
}));

vi.mock("$app/navigation", () => ({
  goto: vi.fn(),
}));

import { i18n } from "#lib/i18n/locale.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import StationMicrophonesPage from "./+page.svelte";

function missingStatus(missingCount: number): Schemas["StationStatus"] {
  return {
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
      recording_count: 0,
      expected_count: 0,
      missing_count: missingCount,
      last_segment_at: null,
    },
    analysis: { pending_count: 0 },
    alerts: { critical_count: 0, warning_count: 1 },
    components: [],
  };
}

afterEach(() => {
  station.status.state = { kind: "loading" };
  station.microphones.state = { kind: "loading" };
  i18n.locale = "en";
});

describe("Station › Microphones page missing-microphone notice (mic2 R5)", () => {
  it("explains a missing microphone in the empty list in English and German", () => {
    station.status.state = { kind: "ok", data: missingStatus(1) };
    station.microphones.state = { kind: "ok", data: { items: [], next_cursor: null } };

    i18n.locale = "en";
    const en = render(StationMicrophonesPage).body;
    expect(en).toContain('data-testid="microphones-none"');
    expect(en).toContain("Microphone missing");
    expect(en).toContain("Connect the microphone. Recording then starts by itself.");

    i18n.locale = "de";
    const de = render(StationMicrophonesPage).body;
    expect(de).toContain("Mikrofon fehlt");
    expect(de).toContain("Schließe das Mikrofon an. Die Aufnahme startet dann von selbst.");

    // Two missing microphones show the count.
    station.status.state = { kind: "ok", data: missingStatus(2) };
    i18n.locale = "en";
    const enTwo = render(StationMicrophonesPage).body;
    expect(enTwo).toContain("2 microphones missing");
    expect(enTwo).toContain("Connect the microphones. Recording then starts by itself.");
  });

  it("shows microphone-missing-notice alongside a connected microphone when one of two is missing (L6)", () => {
    const partialStatus = missingStatus(1);
    partialStatus.recording.recording_count = 1;
    partialStatus.recording.expected_count = 1;
    station.status.state = { kind: "ok", data: partialStatus };
    station.microphones.state = {
      kind: "ok",
      data: {
        items: [
          {
            id: "01900000-0000-7000-8000-000000000077",
            hardware_id: "0869-0389-TEST0001",
            name: "South Mic",
            model: "UltraMic",
            enabled: true,
            enrollment_state: "enrolled",
            connection_state: "connected",
            profile_slug: "default",
            recording: { state: "recording", last_segment_at: "2027-01-01T06:29:50Z" },
            first_seen_at: "2027-01-01T06:00:00Z",
            last_seen_at: "2027-01-01T06:30:00Z",
          } as unknown as Schemas["Microphone"],
        ],
        next_cursor: null,
      },
    };

    i18n.locale = "en";
    const en = render(StationMicrophonesPage).body;
    expect(en).toContain('data-testid="microphone-missing-notice"');
    expect(en).toContain("South Mic");
    expect(en).toContain("Microphone missing");
    expect(en).toContain("Connect the microphone. Recording then starts by itself.");

    i18n.locale = "de";
    const de = render(StationMicrophonesPage).body;
    expect(de).toContain('data-testid="microphone-missing-notice"');
    expect(de).toContain("Mikrofon fehlt");
    expect(de).toContain("Schließe das Mikrofon an. Die Aufnahme startet dann von selbst.");
  });

  it("marks missing-microphone notice as last reported and muted when live status is stale (L4)", () => {
    const stale = {
      asOf: new Date("2027-01-01T06:25:00Z"),
      reason: { kind: "unreachable" as const },
    };
    station.status.state = { kind: "ok", data: missingStatus(1), stale };
    station.microphones.state = { kind: "ok", data: { items: [], next_cursor: null } };

    i18n.locale = "en";
    const enEmpty = render(StationMicrophonesPage).body;
    expect(enEmpty).toContain("Last reported: Microphone missing");
    expect(enEmpty).toContain("bg-muted");
    expect(enEmpty).not.toContain("bg-warning-soft");

    i18n.locale = "de";
    const deEmpty = render(StationMicrophonesPage).body;
    expect(deEmpty).toContain("Zuletzt gemeldet: Mikrofon fehlt");

    // Also with one connected microphone present.
    station.microphones.state = {
      kind: "ok",
      data: {
        items: [
          {
            id: "01900000-0000-7000-8000-000000000088",
            hardware_id: "0869-0389-TEST0002",
            name: "West Mic",
            model: "UltraMic",
            enabled: true,
            enrollment_state: "enrolled",
            connection_state: "connected",
            profile_slug: "default",
            recording: { state: "recording", last_segment_at: "2027-01-01T06:29:50Z" },
            first_seen_at: "2027-01-01T06:00:00Z",
            last_seen_at: "2027-01-01T06:30:00Z",
          } as unknown as Schemas["Microphone"],
        ],
        next_cursor: null,
      },
    };
    i18n.locale = "en";
    const enPartial = render(StationMicrophonesPage).body;
    expect(enPartial).toContain('data-testid="microphone-missing-notice"');
    expect(enPartial).toContain("Last reported: Microphone missing");
    expect(enPartial).toContain("bg-muted");
    expect(enPartial).not.toContain("bg-warning-soft");
  });
});
