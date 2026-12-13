import { afterEach, describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import { type Locale, overwriteGetLocale } from "#lib/paraglide/runtime.js";
import { analysisBadgeLabel, analysisTileText, formatAnalyzerLines } from "./analysis.ts";

let currentLocale: Locale = "en";
overwriteGetLocale(() => currentLocale);

afterEach(() => {
  currentLocale = "en";
});

function statusOf(
  pendingCount: number,
  components: { id: string; kind: string; state: string }[] = [
    { id: "birdnet", kind: "analysis", state: "running" },
  ],
): Schemas["StationStatus"] {
  return {
    analysis: { pending_count: pendingCount },
    components: components.map((component) => ({
      ...component,
      updated_at: "2026-12-05T18:49:50Z",
    })),
  } as unknown as Schemas["StationStatus"];
}

function moduleOf(id: string, overrides: Partial<Schemas["Module"]> = {}): Schemas["Module"] {
  return {
    id,
    category: "analysis",
    available: true,
    enabled: true,
    state: "running",
    message: null,
    activity: { pending_count: 0 },
    updated_at: "2026-12-05T18:00:00Z",
    ...overrides,
  } as Schemas["Module"];
}

function alertOf(
  code: string,
  severity: Schemas["Alert"]["severity"] = "warning",
): Schemas["Alert"] {
  return {
    id: "00000000-0000-4000-8000-000000000002",
    code,
    severity,
    state: "active",
    subject: { type: "module", id: "bats" },
    params: {},
    raised_at: "2026-12-05T18:20:00Z",
  };
}

describe("formatAnalyzerLines", () => {
  it("lists analysis modules by display name and marks switched-off ones as off, never 0 waiting", () => {
    const modules: Schemas["Module"][] = [
      moduleOf("birdnet", { enabled: true, state: "running", activity: { pending_count: 4 } }),
      moduleOf("bats", {
        enabled: false,
        state: "disabled",
        // Even if a stale payload carried 0, an off analyzer must still read as Off.
        activity: { pending_count: 0 },
      }),
      moduleOf("cloud_sync", { category: "sync", enabled: true, state: "running" }),
      moduleOf("future-analyzer", { enabled: true, state: "starting", activity: {} }),
      moduleOf("missing-analyzer", { available: false, enabled: false, state: "unavailable" }),
    ];

    expect(formatAnalyzerLines(modules, "en")).toEqual([
      { id: "birdnet", text: "BirdNET: 4 waiting" },
      { id: "bats", text: "BatDetect: Off" },
      { id: "future-analyzer", text: "future-analyzer: Starting" },
      { id: "missing-analyzer", text: "missing-analyzer: Not available" },
    ]);

    currentLocale = "de";
    expect(formatAnalyzerLines(modules, "de")).toEqual([
      { id: "birdnet", text: "BirdNET: 4 wartend" },
      { id: "bats", text: "BatDetect: Aus" },
      { id: "future-analyzer", text: "future-analyzer: Startet" },
      { id: "missing-analyzer", text: "missing-analyzer: Nicht verfügbar" },
    ]);
  });
});

describe("analysisTileText", () => {
  it("says in words when nothing is waiting", () => {
    const view = analysisTileText(
      statusOf(0),
      [moduleOf("birdnet", { activity: { pending_count: 0 } })],
      {
        locale: "en",
        stale: false,
        state: "ok",
      },
    );
    expect(view.value).toBe("0");
    expect(view.badge).toBe("OK");
    expect(view.detail).toBe("Nothing waiting");
    expect(view.analyzers).toEqual([{ id: "birdnet", text: "BirdNET: 0 waiting" }]);

    currentLocale = "de";
    const de = analysisTileText(statusOf(0), null, { locale: "de", stale: false, state: "ok" });
    expect(de.detail).toBe("Nichts wartet");
    expect(de.analyzers).toEqual([]);
  });

  it("shows singular and plural waiting counts and wraps them as last reported when stale", () => {
    const one = analysisTileText(statusOf(1), null, { locale: "en", stale: false, state: "ok" });
    expect(one.value).toBe("1");
    expect(one.detail).toBe("Recording waiting");

    const many = analysisTileText(statusOf(1234), null, {
      locale: "en",
      stale: true,
      state: "unknown",
    });
    expect(many.value).toBe("1,234");
    expect(many.badge).toBe("Not current");
    expect(many.detail).toBe("Last reported: Recordings waiting");
  });

  it("shows switched off rather than 0 waiting when every analyzer is off", () => {
    const modules = [
      moduleOf("birdnet", { enabled: false, state: "disabled", activity: {} }),
      moduleOf("bats", { enabled: false, state: "disabled", activity: {} }),
    ];
    const status = statusOf(0, [
      { id: "birdnet", kind: "analysis", state: "stopped" },
      { id: "bats", kind: "analysis", state: "stopped" },
    ]);
    const view = analysisTileText(status, modules, {
      locale: "en",
      stale: false,
      state: "neutral",
    });
    expect(view.value).toBe("Switched off");
    expect(view.badge).toBe("Switched off");
    expect(view.detail).toBeNull();
    expect(view.analyzers).toEqual([
      { id: "birdnet", text: "BirdNET: Off" },
      { id: "bats", text: "BatDetect: Off" },
    ]);
  });

  it("picks badge wording from API alerts and component states", () => {
    expect(
      analysisBadgeLabel("warning", { stale: false, alerts: [alertOf("analysis.lagging")] }),
    ).toBe("Lagging");
    expect(
      analysisBadgeLabel("warning", { stale: false, alerts: [alertOf("analysis.stalled")] }),
    ).toBe("Stalled");
    expect(
      analysisBadgeLabel("warning", { stale: false, alerts: [alertOf("analysis.failing")] }),
    ).toBe("Failing");
    expect(
      analysisBadgeLabel("warning", {
        stale: false,
        status: statusOf(2, [{ id: "birdnet", kind: "analysis", state: "starting" }]),
      }),
    ).toBe("Starting");
    expect(analysisBadgeLabel("critical", { stale: false })).toBe("Failed");
    expect(analysisBadgeLabel("unknown", { stale: false })).toBe("Unknown");
  });
});
