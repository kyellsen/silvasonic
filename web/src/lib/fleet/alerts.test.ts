import { describe, expect, it } from "vitest";
import type { FleetSchemas } from "#lib/api/fleet.ts";
import {
  alertDroppedCount,
  alertDurationSeconds,
  alertFilterOf,
  alertNotSentNote,
  alertResolutionLabel,
  alertStateParam,
  alertTone,
  FLEET_ALERT_FILTERS,
  fleetAlertDetail,
  fleetAlertFilterLabel,
  formatAlertDroppedReports,
  isAlertResolved,
  shouldPollAlerts,
  withAlertFilter,
} from "./alerts.ts";

type FleetAlert = FleetSchemas["FleetAlert"];

function makeAlert(overrides: Partial<FleetAlert> = {}): FleetAlert {
  return {
    id: "01a24792-3e5f-7071-8cbd-2e3f4a5b6c7d",
    station_id: "01a24760-5b2e-7c41-9e0a-3f6d2c8b1a07",
    code: "station.silent",
    severity: "critical",
    state: "active",
    subject: null,
    params: { last_report_at: "2026-12-05T15:50:00Z" },
    raised_at: "2026-12-05T16:00:00Z",
    resolved_at: null,
    ...overrides,
  };
}

describe("fleet alert history filters", () => {
  it("defaults to active and reads valid URL filter choices", () => {
    expect(FLEET_ALERT_FILTERS).toEqual(["active", "all", "resolved"]);
    expect(alertFilterOf(new URLSearchParams())).toBe("active");
    expect(alertFilterOf(new URLSearchParams("alerts=active"))).toBe("active");
    expect(alertFilterOf(new URLSearchParams("alerts=all"))).toBe("all");
    expect(alertFilterOf(new URLSearchParams("alerts=resolved"))).toBe("resolved");
    expect(alertFilterOf(new URLSearchParams("alerts=bogus"))).toBe("active");
  });

  it("writes the filter to URL params while omitting the default and keeping other params", () => {
    const base = new URLSearchParams("state=silent");
    expect(withAlertFilter(base, "all").toString()).toBe("state=silent&alerts=all");
    expect(withAlertFilter(base, "resolved").toString()).toBe("state=silent&alerts=resolved");
    expect(
      withAlertFilter(new URLSearchParams("state=silent&alerts=resolved"), "active").toString(),
    ).toBe("state=silent");
  });

  it("maps each choice to the listFleetAlerts state query parameter", () => {
    expect(alertStateParam("active")).toEqual(["active"]);
    expect(alertStateParam("resolved")).toEqual(["resolved"]);
    expect(alertStateParam("all")).toBeUndefined();
  });

  it("provides localized filter labels", () => {
    expect(fleetAlertFilterLabel("active")).toBe("Active");
    expect(fleetAlertFilterLabel("all")).toBe("All");
    expect(fleetAlertFilterLabel("resolved")).toBe("Resolved");
  });

  it("polls active alerts on page 1 and retries unreachable/failed history until loaded", () => {
    expect(shouldPollAlerts("active", "ok", false)).toBe(true);
    expect(shouldPollAlerts("active", "unreachable", false)).toBe(true);
    expect(shouldPollAlerts("active", "problem", false)).toBe(true);
    expect(shouldPollAlerts("active", "ok", true)).toBe(false);
    expect(shouldPollAlerts("active", "unavailable", false)).toBe(false);

    for (const history of ["resolved", "all"] as const) {
      expect(shouldPollAlerts(history, "loading", false)).toBe(true);
      expect(shouldPollAlerts(history, "unreachable", false)).toBe(true);
      expect(shouldPollAlerts(history, "problem", false)).toBe(true);
      expect(shouldPollAlerts(history, "ok", false)).toBe(false);
      expect(shouldPollAlerts(history, "ok", true)).toBe(false);
      expect(shouldPollAlerts(history, "unavailable", false)).toBe(false);
    }
  });
});

describe("fleet alert formatting and resolution labels", () => {
  it("labels every known params.resolution value and passes unknown open-enum values through", () => {
    expect(alertResolutionLabel("reported")).toBe("Station reported again");
    expect(alertResolutionLabel("recording")).toBe("Microphone recording again");
    expect(alertResolutionLabel("not_expected")).toBe("Microphone no longer expected to record");
    expect(alertResolutionLabel("cleared")).toBe("Condition cleared");
    expect(alertResolutionLabel("retired")).toBe("Station retired");
    expect(alertResolutionLabel("manual_reset")).toBe("manual_reset");
    expect(alertResolutionLabel("")).toBeNull();
    expect(alertResolutionLabel(null)).toBeNull();
    expect(alertResolutionLabel(undefined)).toBeNull();
    expect(alertResolutionLabel(42)).toBeNull();
  });

  it("marks alerts of bench and delivered stations as not sent out, and leaves field alerts unmarked", () => {
    expect(alertNotSentNote("prepared")).toBeTruthy();
    expect(alertNotSentNote("delivered")).toBeTruthy();
    expect(alertNotSentNote("reporting")).toBeNull();
    expect(alertNotSentNote("retired")).toBeNull();
    expect(alertNotSentNote("staging")).toBeNull();
    expect(alertNotSentNote(undefined)).toBeNull();
  });

  it("distinguishes active from resolved alerts and marks resolved ones neutrally", () => {
    const activeCritical = makeAlert({ state: "active", severity: "critical", resolved_at: null });
    const activeWarning = makeAlert({ state: "active", severity: "warning", resolved_at: null });
    const activeInfo = makeAlert({ state: "active", severity: "info", resolved_at: null });
    const resolved = makeAlert({
      state: "resolved",
      severity: "critical",
      resolved_at: "2026-12-05T17:15:00Z",
    });

    expect(isAlertResolved(activeCritical)).toBe(false);
    expect(isAlertResolved(resolved)).toBe(true);
    expect(alertTone(activeCritical)).toBe("danger");
    expect(alertTone(activeWarning)).toBe("warning");
    expect(alertTone(activeInfo)).toBe("neutral");
    expect(alertTone(resolved)).toBe("neutral");
  });

  it("uses only the server-reported params.duration_s and returns null when omitted", () => {
    expect(
      alertDurationSeconds(
        makeAlert({
          state: "resolved",
          raised_at: "2026-12-05T16:00:00Z",
          resolved_at: "2026-12-05T17:10:00Z",
          params: { resolution: "recording", duration_s: 3600 },
        }),
      ),
    ).toBe(3600);

    // The server omits duration_s deliberately for not_expected (and wherever unmeasurable).
    expect(
      alertDurationSeconds(
        makeAlert({
          code: "recording.stalled",
          state: "resolved",
          raised_at: "2026-12-05T16:00:00Z",
          resolved_at: "2026-12-05T17:00:00Z",
          params: { resolution: "not_expected" },
        }),
      ),
    ).toBeNull();

    expect(
      alertDurationSeconds(
        makeAlert({
          state: "resolved",
          raised_at: "2026-12-05T16:00:00Z",
          resolved_at: "2026-12-05T16:45:00Z",
          params: { resolution: "cleared" },
        }),
      ),
    ).toBeNull();

    expect(
      alertDurationSeconds(makeAlert({ state: "active", resolved_at: null, params: {} })),
    ).toBeNull();
  });

  it("reads positive dropped_count from resolved alert params and formats singular/plural", () => {
    expect(alertDroppedCount(makeAlert({ params: { dropped_count: 5 } }))).toBe(5);
    expect(alertDroppedCount(makeAlert({ params: { dropped_count: 0 } }))).toBeNull();
    expect(alertDroppedCount(makeAlert({ params: {} }))).toBeNull();
    expect(formatAlertDroppedReports(1, "en")).toBe("1 dropped report");
    expect(formatAlertDroppedReports(3, "en")).toBe("3 dropped reports");
  });

  it("omits active last-report detail on resolved silence alerts while keeping stall microphone detail", () => {
    const now = new Date("2026-12-05T18:50:00Z");
    const activeSilent = makeAlert();
    expect(fleetAlertDetail(activeSilent, () => null, "en", now)).toBe("last report 3 hr. ago");

    const resolvedSilent = makeAlert({
      state: "resolved",
      resolved_at: "2026-12-05T17:00:00Z",
      params: { last_report_at: "2026-12-05T15:50:00Z", resolution: "reported" },
    });
    expect(fleetAlertDetail(resolvedSilent, () => null, "en", now)).toBeNull();

    const resolvedStall = makeAlert({
      code: "recording.stalled",
      state: "resolved",
      subject: { type: "microphone", id: "mic-1" },
      resolved_at: "2026-12-05T17:00:00Z",
      params: { microphone_name: "Teich Nord", resolution: "recording" },
    });
    expect(fleetAlertDetail(resolvedStall, () => null, "en", now)).toBe("Teich Nord");
  });
});
