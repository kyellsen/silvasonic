import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import { alertDetail, alertPath, alertRemedy } from "./alerts.ts";

const MICROPHONE = "01a24748-a3ed-7e11-8048-b9c8d01814e4";

function alert(change: Partial<Schemas["Alert"]>): Schemas["Alert"] {
  return {
    id: "270c9a53-e930-52cb-b2eb-994272c73bf8",
    code: "clock.unsynced",
    severity: "warning",
    state: "active",
    subject: null,
    params: {},
    raised_at: "2026-12-05T17:32:24Z",
    ...change,
  };
}

const names = (id: string): string | null => (id === MICROPHONE ? "UltraMic" : null);

describe("alertDetail", () => {
  it("names the microphone that does not record", () => {
    const stalled = alert({
      code: "recording.stalled",
      subject: { type: "microphone", id: MICROPHONE },
    });
    expect(alertDetail(stalled, names, "en")).toBe("UltraMic");
  });

  it("says how full the storage is and how many recordings wait", () => {
    const storage = alert({ code: "storage.warning", params: { used_percent: 82.4 } });
    expect(alertDetail(storage, names, "en")).toBe("82% used");
    const sync = alert({ code: "sync.failing", params: { pending_count: 1385 } });
    expect(alertDetail(sync, names, "en")).toBe("1,385 recordings waiting");
  });

  it("names the analyzer that fails", () => {
    const failing = alert({
      code: "analysis.failing",
      subject: { type: "module", id: "birdnet" },
      params: { failed_count: 24 },
    });
    expect(alertDetail(failing, names, "en")).toBe("BirdNET · 24 recordings failed");
  });

  it("names the analyzer that stopped and when its oldest waiting recording was made", () => {
    const stalled = alert({
      code: "analysis.stalled",
      subject: { type: "module", id: "bats" },
      params: { oldest_waiting_at: "2026-12-05T17:00:00Z", last_finished_at: null },
    });
    expect(alertDetail(stalled, names, "en", new Date("2026-12-05T19:00:00Z"))).toBe(
      "BatDetect · oldest recorded 2 hr. ago",
    );
  });

  it("names the analyzer that does not keep up and how many recordings wait", () => {
    const lagging = alert({
      code: "analysis.lagging",
      subject: { type: "module", id: "birdnet" },
      params: { oldest_waiting_at: "2026-12-04T17:00:00Z", lagging_count: 1385 },
    });
    expect(alertDetail(lagging, names, "en", new Date("2026-12-05T19:00:00Z"))).toBe(
      "BirdNET · 1,385 recordings waiting · oldest recorded yesterday",
    );
  });

  it("tells a stalled analyzer's remedy from a lagging one's", () => {
    expect(alertRemedy("analysis.stalled")).not.toBe(alertRemedy("analysis.lagging"));
    expect(alertRemedy("analysis.lagging")).toContain("resources");
    expect(alertRemedy("storage.warning")).toBeNull();
  });

  it("has nothing to add where a known alert carries nothing", () => {
    expect(alertDetail(alert({}), names, "en")).toBeNull();
    expect(alertDetail(alert({ code: "storage.critical" }), names, "en")).toBeNull();
    expect(alertDetail(alert({ code: "analysis.lagging", params: {} }), names, "en")).toBeNull();
  });

  it("shows an unknown code's subject and parameters as the API sent them", () => {
    const unknown = alert({
      code: "module.failed",
      subject: { type: "module", id: "bats" },
      params: { restarts: 1200, reason: "oom", since: null },
    });
    expect(alertDetail(unknown, names, "en")).toBe(
      "module bats · restarts: 1,200 · reason: oom · since: null",
    );
    expect(alertDetail(alert({ code: "update.available" }), names, "en")).toBeNull();
  });
});

describe("alertPath", () => {
  it("leads to the page of the cause", () => {
    expect(alertPath("recording.stalled")).toBe("/station");
    expect(alertPath("storage.critical")).toBe("/station/storage");
    expect(alertPath("clock.unsynced")).toBe("/station/diagnostics");
    expect(alertPath("analysis.stalled")).toBe("/station/modules");
    expect(alertPath("analysis.lagging")).toBe("/station/modules");
    expect(alertPath("sync.budget_exhausted")).toBe("/station/storage");
  });

  it("leads nowhere for a cause no page shows yet", () => {
    expect(alertPath("station.location_missing")).toBeNull();
    expect(alertPath("update.available")).toBeNull();
  });
});
