import { describe, expect, it, vi } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import {
  highestAlertSeverity,
  notifyOverviewRecovered,
  subscribeOverviewRecovered,
  topOpenAlerts,
} from "./alerts.ts";

function alert(
  id: string,
  severity: Schemas["Alert"]["severity"],
  raised_at: string,
  code = "storage.warning",
): Schemas["Alert"] {
  return {
    id,
    code,
    severity,
    state: "active",
    subject: null,
    params: {},
    raised_at,
  };
}

describe("topOpenAlerts", () => {
  it("returns an empty list when no alert is open", () => {
    expect(topOpenAlerts([])).toEqual([]);
  });

  it("orders most severe first, then newest, and caps at three without mutating input", () => {
    const olderWarning = alert("w1", "warning", "2026-12-05T12:00:00Z", "storage.warning");
    const newestInfo = alert("i1", "info", "2026-12-05T18:45:00Z", "update.available");
    const olderCritical = alert("c1", "critical", "2026-12-05T18:00:00Z", "storage.critical");
    const newerWarning = alert("w2", "warning", "2026-12-05T18:20:00Z", "analysis.lagging");
    const newestCritical = alert("c2", "critical", "2026-12-05T18:10:00Z", "recording.stalled");
    const input = [olderWarning, newestInfo, olderCritical, newerWarning, newestCritical];
    const snapshot = [...input];

    const top = topOpenAlerts(input);
    expect(top.map((item) => item.id)).toEqual(["c2", "c1", "w2"]);
    expect(input).toEqual(snapshot);
  });

  it("places info after warning and unknown severities last", () => {
    const info = alert("i1", "info", "2026-12-05T18:40:00Z");
    const warning = alert("w1", "warning", "2026-12-05T12:00:00Z");
    const unknown = {
      ...alert("u1", "info", "2026-12-05T18:49:00Z"),
      severity: "notice" as Schemas["Alert"]["severity"],
    };

    expect(topOpenAlerts([unknown, info, warning]).map((item) => item.id)).toEqual([
      "w1",
      "i1",
      "u1",
    ]);
  });

  it("keeps fewer than three alerts intact and handles custom limits", () => {
    const a = alert("a", "warning", "2026-12-05T18:00:00Z");
    const b = alert("b", "critical", "2026-12-05T17:00:00Z");
    expect(topOpenAlerts([a, b]).map((item) => item.id)).toEqual(["b", "a"]);
    expect(topOpenAlerts([a, b], 1).map((item) => item.id)).toEqual(["b"]);
  });

  it("falls back to id tie-breaking when two alerts both have unparseable timestamps", () => {
    const valid = alert("v1", "warning", "2026-12-05T18:00:00Z");
    const invalidB = alert("b", "warning", "not-a-timestamp");
    const invalidA = alert("a", "warning", "also-invalid");
    expect(topOpenAlerts([invalidB, invalidA]).map((item) => item.id)).toEqual(["a", "b"]);
    expect(topOpenAlerts([invalidB, valid, invalidA]).map((item) => item.id)).toEqual([
      "v1",
      "a",
      "b",
    ]);
  });
});

describe("highestAlertSeverity", () => {
  it("returns null for empty lists, else the highest severity present", () => {
    expect(highestAlertSeverity([])).toBeNull();
    expect(highestAlertSeverity([alert("i1", "info", "2026-12-05T18:00:00Z")])).toBe("info");
    expect(
      highestAlertSeverity([
        {
          ...alert("u1", "info", "2026-12-05T18:00:00Z"),
          severity: "notice" as Schemas["Alert"]["severity"],
        },
      ]),
    ).toBe("info");
    expect(
      highestAlertSeverity([
        alert("i1", "info", "2026-12-05T18:10:00Z"),
        alert("w1", "warning", "2026-12-05T18:00:00Z"),
      ]),
    ).toBe("warning");
    expect(
      highestAlertSeverity([
        alert("i1", "info", "2026-12-05T18:10:00Z"),
        alert("w1", "warning", "2026-12-05T18:05:00Z"),
        alert("c1", "critical", "2026-12-05T18:00:00Z"),
      ]),
    ).toBe("critical");
  });
});

describe("subscribeOverviewRecovered", () => {
  it("notifies subscribed listeners and stops notifying once unsubscribed", () => {
    const first = vi.fn();
    const second = vi.fn();
    const stopFirst = subscribeOverviewRecovered(first);
    const stopSecond = subscribeOverviewRecovered(second);

    notifyOverviewRecovered();
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenCalledTimes(1);

    stopFirst();
    notifyOverviewRecovered();
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenCalledTimes(2);

    stopSecond();
    notifyOverviewRecovered();
    expect(second).toHaveBeenCalledTimes(2);
  });
});
