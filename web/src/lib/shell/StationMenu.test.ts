import { render } from "svelte/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Schemas } from "#lib/api/client.ts";

const mockPage = vi.hoisted(() => ({
  url: new URL("http://station.local/"),
  pathname: "/",
}));

vi.mock("$app/state", () => ({
  page: mockPage,
}));

vi.mock("$app/navigation", () => ({
  goto: vi.fn(),
}));

vi.mock("#lib/components/ui/dropdown-menu/index.ts", () => {
  const passthrough = (
    payload: unknown,
    props: { children?: (payload: unknown) => void },
  ): void => {
    props.children?.(payload);
  };
  return {
    Root: passthrough,
    Trigger: passthrough,
    Content: passthrough,
    Label: passthrough,
    Separator: () => {},
    Item: passthrough,
  };
});

import { i18n } from "#lib/i18n/locale.svelte.ts";
import StationMenu from "./StationMenu.svelte";
import { station } from "./station.svelte.ts";

function menuStatus(
  recording: number,
  expected: number,
  missingCount: number,
): Schemas["StationStatus"] {
  return {
    state: missingCount > 0 ? "degraded" : "ok",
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
    alerts: { critical_count: 0, warning_count: missingCount > 0 ? 1 : 0 },
    components: [],
  };
}

afterEach(() => {
  station.status.state = { kind: "loading" };
  station.identity.state = { kind: "loading" };
  station.sync.state = { kind: "loading" };
  i18n.locale = "en";
  vi.unstubAllGlobals();
});

describe("StationMenu missing-microphone branch (mic2 R5, L6)", () => {
  it("shows missing-microphone wording instead of 0 of 0 microphones in EN and DE", () => {
    vi.stubGlobal("location", { host: "station.local" });
    station.status.state = { kind: "ok", data: menuStatus(0, 0, 1) };

    i18n.locale = "en";
    const en = render(StationMenu).body;
    expect(en).toContain("Microphone missing");
    expect(en).not.toContain("0 of 0 microphones");
    expect(en).toContain('data-tone="warning"');

    i18n.locale = "de";
    const de = render(StationMenu).body;
    expect(de).toContain("Mikrofon fehlt");
    expect(de).not.toContain("0 von 0 Mikrofonen");

    station.status.state = { kind: "ok", data: menuStatus(0, 0, 2) };
    i18n.locale = "en";
    const enTwo = render(StationMenu).body;
    expect(enTwo).toContain("2 microphones missing");
  });

  it("shows danger dot and names both disconnected and missing microphones when last mic is unplugged (M1)", () => {
    vi.stubGlobal("location", { host: "station.local" });
    const combined = menuStatus(0, 0, 1);
    combined.components = [
      {
        id: "capture:mic-1",
        kind: "capture",
        state: "stopped",
        message: "microphone_not_connected",
        updated_at: "2027-01-01T06:30:00Z",
      },
      {
        id: "capture:missing",
        kind: "capture",
        state: "stopped",
        message: "microphone_missing",
        updated_at: "2027-01-01T06:30:00Z",
      },
    ];
    station.status.state = { kind: "ok", data: combined };

    i18n.locale = "en";
    const en = render(StationMenu).body;
    expect(en).toContain('data-tone="danger"');
    expect(en).toContain("Microphone not connected");
    expect(en).toContain("Microphone missing");
  });

  it("names missing microphones alongside the recording count when another microphone records", () => {
    vi.stubGlobal("location", { host: "station.local" });
    station.status.state = { kind: "ok", data: menuStatus(1, 1, 1) };

    i18n.locale = "en";
    const en = render(StationMenu).body;
    expect(en).toContain('data-tone="warning"');
    expect(en).toContain("1 of 1 microphones");
    expect(en).toContain("Microphone missing");

    i18n.locale = "de";
    const de = render(StationMenu).body;
    expect(de).toContain("1 von 1 Mikrofonen");
    expect(de).toContain("Mikrofon fehlt");

    station.status.state = { kind: "ok", data: menuStatus(1, 1, 2) };
    i18n.locale = "en";
    const enTwo = render(StationMenu).body;
    expect(enTwo).toContain("1 of 1 microphones");
    expect(enTwo).toContain("2 microphones missing");
  });
});
