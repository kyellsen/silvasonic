import { describe, expect, it } from "vitest";
import { customPeriodError } from "#lib/logs/window.ts";
import {
  buildUploadQuery,
  hasActiveUploadFilters,
  parseUploadFilters,
  withUploadFilters,
} from "./uploads-filter.ts";

describe("uploads status and period filters", () => {
  const now = new Date("2026-12-05T18:50:00Z");

  it("defaults to all attempts and no period when URL params are absent or invalid", () => {
    const parsed = parseUploadFilters(new URLSearchParams("uploads=other&uploads_period=99d"));
    expect(parsed).toEqual({ shown: "all", period: { kind: "none" } });
    expect(hasActiveUploadFilters(parsed)).toBe(false);
    expect(buildUploadQuery(parsed, now, "Europe/Berlin")).toEqual({});
  });

  it("round-trips status and preset periods (1h, 24h) in URL params while keeping range", () => {
    const params = withUploadFilters(new URLSearchParams("range=7d"), {
      shown: "failed",
      period: { kind: "preset", preset: "1h" },
    });
    expect(params.toString()).toBe("range=7d&uploads_period=1h&uploads=failed");
    const parsed = parseUploadFilters(params);
    expect(parsed).toEqual({ shown: "failed", period: { kind: "preset", preset: "1h" } });
    expect(hasActiveUploadFilters(parsed)).toBe(true);
    expect(buildUploadQuery(parsed, now, "Europe/Berlin")).toEqual({
      success: false,
      from: "2026-12-05T17:50:00.000Z",
      to: "2026-12-05T18:50:00.000Z",
    });

    const dayParams = withUploadFilters(params, {
      shown: "succeeded",
      period: { kind: "preset", preset: "24h" },
    });
    expect(buildUploadQuery(parseUploadFilters(dayParams), now, "Europe/Berlin")).toEqual({
      success: true,
      from: "2026-12-04T18:50:00.000Z",
      to: "2026-12-05T18:50:00.000Z",
    });
  });

  it("resolves custom from/to bounds in the station time zone", () => {
    const params = withUploadFilters(new URLSearchParams(), {
      shown: "all",
      period: {
        kind: "custom",
        from: { year: 2026, month: 12, day: 5, hour: 18, minute: 0 },
        to: { year: 2026, month: 12, day: 5, hour: 19, minute: 30 },
      },
    });
    expect(params.get("uploads_from")).toBe("2026-12-05T18:00");
    expect(params.get("uploads_to")).toBe("2026-12-05T19:30");
    expect(params.get("uploads_period")).toBeNull();
    expect(params.get("uploads")).toBeNull();

    const parsed = parseUploadFilters(params);
    expect(hasActiveUploadFilters(parsed)).toBe(true);
    expect(buildUploadQuery(parsed, now, "Europe/Berlin")).toEqual({
      from: "2026-12-05T17:00:00.000Z",
      to: "2026-12-05T18:30:00.000Z",
    });
  });

  it("clears period parameters when returning to all time", () => {
    const start = new URLSearchParams("uploads=failed&uploads_from=2026-12-05T18:00");
    const cleared = withUploadFilters(start, {
      shown: "failed",
      period: { kind: "none" },
    });
    expect(cleared.toString()).toBe("uploads=failed");
  });

  it("flags URL upload bounds that invert across a clock change", () => {
    const parsed = parseUploadFilters(
      new URLSearchParams("uploads_from=2026-03-29T02:30&uploads_to=2026-03-29T03:00"),
    );
    expect(parsed.period.kind).toBe("custom");
    expect(customPeriodError(parsed.period, "Europe/Berlin")).toBe("clock_change");
  });
});
