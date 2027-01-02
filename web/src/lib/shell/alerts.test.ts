import { render } from "svelte/server";
import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import AlertList from "./AlertList.svelte";
import { alertDetail, alertPath, alertRemedy, minSeverityParam } from "./alerts.ts";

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

  it("takes a fleet alert's own name of the microphone where the lookup has none", () => {
    const stalled = alert({
      code: "recording.stalled",
      subject: { type: "microphone", id: "8e0f3a4c-0b6e-4c55-9d8e-2f1a3b4c5d6e" },
      params: { microphone_name: "Garten Süd", last_segment_at: "2026-12-05T17:20:00Z" },
    });
    expect(alertDetail(stalled, names, "en")).toBe("Garten Süd");
  });

  it("words microphone.missing detail, remedy, and path in English and German (mic2 R5)", () => {
    const oneOfOne = alert({
      code: "microphone.missing",
      params: { expected_count: 1, missing_count: 1 },
    });
    const oneOfTwo = alert({
      code: "microphone.missing",
      params: { expected_count: 2, missing_count: 1 },
    });
    const twoOfTwo = alert({
      code: "microphone.missing",
      params: { expected_count: 2, missing_count: 2 },
    });
    expect(alertPath("microphone.missing")).toBe("/station");
    const previous = i18n.locale;
    try {
      i18n.locale = "en";
      expect(alertDetail(oneOfOne, names, "en")).toBeNull();
      expect(alertDetail(oneOfTwo, names, "en")).toBe("1 of 2 microphones missing");
      expect(alertDetail(twoOfTwo, names, "en")).toBe("2 of 2 microphones missing");
      expect(alertRemedy("microphone.missing", oneOfOne.params)).toBe(
        "Connect the microphone. Recording then starts by itself.",
      );
      expect(alertRemedy("microphone.missing", twoOfTwo.params)).toBe(
        "Connect the microphones. Recording then starts by itself.",
      );
      expect(
        render(AlertList, {
          props: {
            alerts: [twoOfTwo],
            microphoneName: names,
            now: new Date("2026-12-05T17:35:00Z"),
          },
        }).body,
      ).toContain("Connect the microphones. Recording then starts by itself.");

      i18n.locale = "de";
      expect(alertDetail(oneOfOne, names, "de")).toBeNull();
      expect(alertDetail(oneOfTwo, names, "de")).toBe("1 von 2 Mikrofonen fehlt");
      expect(alertDetail(twoOfTwo, names, "de")).toBe("2 von 2 Mikrofonen fehlen");
      expect(alertRemedy("microphone.missing", oneOfOne.params)).toBe(
        "Schließe das Mikrofon an. Die Aufnahme startet dann von selbst.",
      );
      expect(alertRemedy("microphone.missing", twoOfTwo.params)).toBe(
        "Schließe die Mikrofone an. Die Aufnahme startet dann von selbst.",
      );
      expect(
        render(AlertList, {
          props: {
            alerts: [twoOfTwo],
            microphoneName: names,
            now: new Date("2026-12-05T17:35:00Z"),
          },
        }).body,
      ).toContain("Schließe die Mikrofone an. Die Aufnahme startet dann von selbst.");
    } finally {
      i18n.locale = previous;
    }
  });

  it("says when a silent station last reported", () => {
    const silent = alert({
      code: "station.silent",
      severity: "critical",
      params: { last_report_at: "2026-12-05T15:32:24Z" },
    });
    expect(alertDetail(silent, names, "en", new Date("2026-12-05T17:32:24Z"))).toBe(
      "last report 2 hr. ago",
    );
  });

  it("names both board serials and when station.duplicate was seen, with an explanation in English and German", () => {
    const duplicate = alert({
      code: "station.duplicate",
      severity: "critical",
      params: {
        board_serial: "10000000aaaa1111",
        previous_board_serial: "10000000bbbb2222",
        duplicate_seen_at: "2026-12-05T17:20:00Z",
      },
    });
    const now = new Date("2026-12-05T17:30:00Z");
    const previous = i18n.locale;
    try {
      i18n.locale = "en";
      const enDetail = alertDetail(duplicate, names, "en", now);
      expect(enDetail).toContain("10000000aaaa1111");
      expect(enDetail).toContain("10000000bbbb2222");
      expect(enDetail).toContain("10 min. ago");
      const enRemedy = alertRemedy("station.duplicate");
      expect(enRemedy).toBeTruthy();
      expect(enRemedy?.toLowerCase()).toContain("two devices");

      i18n.locale = "de";
      const deDetail = alertDetail(duplicate, names, "de", now);
      expect(deDetail).toContain("10000000aaaa1111");
      expect(deDetail).toContain("10000000bbbb2222");
      expect(deDetail).toContain("vor 10 Min.");
      const deRemedy = alertRemedy("station.duplicate");
      expect(deRemedy).toBeTruthy();
      expect(deRemedy?.toLowerCase()).toContain("zwei geräte");
    } finally {
      i18n.locale = previous;
    }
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

  it("says why the upload fails, and a reason it does not know as another cause", () => {
    const full = alert({
      code: "sync.failing",
      params: { pending_count: 12, reason: "target_full" },
    });
    expect(alertDetail(full, names, "en")).toBe("Target is full · 12 recordings waiting");
    const invalid = alert({ code: "sync.failing", params: { reason: "config_invalid" } });
    expect(alertDetail(invalid, names, "en")).toBe(
      "The upload settings are invalid; nothing is uploaded until they are corrected",
    );
    const upload = alert({ code: "sync.failing", params: { reason: "upload_failed" } });
    expect(alertDetail(upload, names, "en")).toBe("An upload failed");
    const later = alert({
      code: "sync.failing",
      params: { pending_count: 3, reason: "quota_revoked" },
    });
    expect(alertDetail(later, names, "en")).toBe("Another cause · 3 recordings waiting");
  });

  it("says how far the budget is ahead of its pace and when it runs out", () => {
    const ahead = alert({
      code: "sync.budget_ahead",
      params: {
        used_bytes: 1_200_000_000_000,
        allowance_bytes: 800_000_000_000,
        exhausted_on: "2027-01-20",
      },
    });
    expect(alertDetail(ahead, names, "en")).toBe(
      "1.2\u00a0TB uploaded, 800\u00a0GB allowed by now · runs out on Jan 20, 2027",
    );
    const noDay = alert({
      code: "sync.budget_ahead",
      params: {
        used_bytes: 1_200_000_000_000,
        allowance_bytes: 800_000_000_000,
        exhausted_on: null,
      },
    });
    expect(alertDetail(noDay, names, "en")).toBe(
      "1.2\u00a0TB uploaded, 800\u00a0GB allowed by now",
    );
  });

  it("tells a budget used up from a budget period that has ended", () => {
    const used = alert({
      code: "sync.budget_exhausted",
      params: {
        used_bytes: 2_500_000_000_000,
        budget_bytes: 2_500_000_000_000,
        phase: "exhausted",
      },
    });
    expect(alertDetail(used, names, "en")).toBe("2.5\u00a0TB of 2.5\u00a0TB uploaded");
    const ended = alert({
      code: "sync.budget_exhausted",
      params: { used_bytes: 1_900_000_000_000, budget_bytes: 2_500_000_000_000, phase: "ended" },
    });
    expect(alertDetail(ended, names, "en")).toBe(
      "The budget period has ended; 1.9\u00a0TB uploaded",
    );
    expect(alertRemedy("sync.budget_ahead")).toContain("only warns");
    expect(alertRemedy("sync.budget_exhausted")).toBe(alertRemedy("sync.budget_ahead"));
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
    expect(alertPath("sync.budget_ahead")).toBe("/station/storage");
  });

  it("leads nowhere for a cause no page shows yet", () => {
    expect(alertPath("station.location_missing")).toBeNull();
    expect(alertPath("update.available")).toBeNull();
  });
});

describe("minSeverityParam", () => {
  it("omits min_severity for all and maps warning and critical directly", () => {
    expect(minSeverityParam("all")).toBeUndefined();
    expect(minSeverityParam("warning")).toBe("warning");
    expect(minSeverityParam("critical")).toBe("critical");
  });
});
