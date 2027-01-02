import { render } from "svelte/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Schemas } from "#lib/api/client.ts";

const mockPage = vi.hoisted(() => ({
  url: new URL("http://localhost/station/diagnostics"),
  pathname: "/station/diagnostics",
}));

vi.mock("$app/state", () => ({
  page: mockPage,
}));

vi.mock("$app/navigation", () => ({
  goto: vi.fn(),
}));

import { i18n } from "#lib/i18n/locale.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import DiagnosticsPage from "./+page.svelte";

function diagnosticsStatus(
  recording: number,
  expected: number,
  missingCount: number,
): Schemas["StationStatus"] {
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
      recording_count: recording,
      expected_count: expected,
      missing_count: missingCount,
      last_segment_at: null,
    },
    analysis: { pending_count: 0 },
    alerts: { critical_count: 0, warning_count: 1 },
    components: [
      {
        id: "capture:missing",
        kind: "capture",
        state: "stopped",
        message: "microphone_missing",
        updated_at: "2027-01-01T06:30:00Z",
      },
    ],
  };
}

afterEach(() => {
  station.status.state = { kind: "loading" };
  station.identity.state = { kind: "loading" };
  i18n.locale = "en";
});

describe("Station › Diagnostics page missing-microphone display (L7)", () => {
  it("shows missing-microphone label instead of bare 0 of 0 and gives capture:missing warning tone", () => {
    station.status.state = { kind: "ok", data: diagnosticsStatus(0, 0, 1) };

    i18n.locale = "en";
    const en = render(DiagnosticsPage).body;
    expect(en).not.toContain("0 of 0 microphones");
    expect(en).toContain("Microphone missing");
    expect(en).toContain('data-tone="warning"');

    i18n.locale = "de";
    const de = render(DiagnosticsPage).body;
    expect(de).not.toContain("0 von 0 Mikrofonen");
    expect(de).toContain("Mikrofon fehlt");

    // Partial microphones recording with one still missing shows both counts and missing label.
    station.status.state = { kind: "ok", data: diagnosticsStatus(1, 1, 1) };
    i18n.locale = "en";
    const partial = render(DiagnosticsPage).body;
    expect(partial).toContain("1 of 1 microphones");
    expect(partial).toContain("Microphone missing");
  });
});
