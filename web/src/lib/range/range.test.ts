import { describe, expect, it } from "vitest";
import { bucketOf, parseRange, rangeSearch, resolveRange, seasonYear, withRange } from "./range.ts";

const BERLIN = "Europe/Berlin";
const iso = (date: Date): string => date.toISOString();

describe("parseRange", () => {
  it("reads an address without a range as today", () => {
    expect(parseRange(new URLSearchParams(""))).toEqual({ kind: "preset", preset: "today" });
  });

  it("reads a preset", () => {
    expect(parseRange(new URLSearchParams("range=7d"))).toEqual({ kind: "preset", preset: "7d" });
  });

  it("falls back to today for an unknown preset", () => {
    expect(parseRange(new URLSearchParams("range=decade"))).toEqual({
      kind: "preset",
      preset: "today",
    });
  });

  it("reads a range of its own and drops the minutes", () => {
    expect(parseRange(new URLSearchParams("from=2026-12-01T06:30&to=2026-12-03T18:00"))).toEqual({
      kind: "custom",
      from: { year: 2026, month: 12, day: 1, hour: 6 },
      to: { year: 2026, month: 12, day: 3, hour: 18 },
    });
  });

  it("refuses a range that ends before it starts", () => {
    expect(parseRange(new URLSearchParams("from=2026-12-03T18:00&to=2026-12-01T06:00"))).toEqual({
      kind: "preset",
      preset: "today",
    });
  });
});

describe("withRange and rangeSearch", () => {
  it("keeps other parameters and writes nothing for the default", () => {
    const next = withRange(new URLSearchParams("tab=storage&range=7d"), {
      kind: "preset",
      preset: "today",
    });
    expect(next.toString()).toBe("tab=storage");
  });

  it("replaces a preset by a range of its own", () => {
    const next = withRange(new URLSearchParams("range=7d"), {
      kind: "custom",
      from: { year: 2026, month: 12, day: 1, hour: 6 },
      to: { year: 2026, month: 12, day: 3, hour: 18 },
    });
    expect(next.get("range")).toBeNull();
    expect(next.get("from")).toBe("2026-12-01T06:00");
    expect(next.get("to")).toBe("2026-12-03T18:00");
  });

  it("carries only the range from page to page", () => {
    expect(rangeSearch(new URLSearchParams("range=30d&selected=abc"))).toBe("?range=30d");
    expect(rangeSearch(new URLSearchParams("selected=abc"))).toBe("");
  });
});

describe("resolveRange", () => {
  // 2026-12-05 14:20 in Berlin (UTC+1).
  const now = new Date("2026-12-05T13:20:00Z");

  it("today is the local day, in whole UTC hours", () => {
    const window = resolveRange({ kind: "preset", preset: "today" }, now, BERLIN);
    expect(iso(window.from)).toBe("2026-12-04T23:00:00.000Z");
    expect(iso(window.to)).toBe("2026-12-05T23:00:00.000Z");
  });

  it("24 h ends with the running hour", () => {
    const window = resolveRange({ kind: "preset", preset: "24h" }, now, BERLIN);
    expect(iso(window.from)).toBe("2026-12-04T14:00:00.000Z");
    expect(iso(window.to)).toBe("2026-12-05T14:00:00.000Z");
  });

  it("7 days are seven local days, the last one today", () => {
    const window = resolveRange({ kind: "preset", preset: "7d" }, now, BERLIN);
    expect(iso(window.from)).toBe("2026-11-28T23:00:00.000Z");
    expect(iso(window.to)).toBe("2026-12-05T23:00:00.000Z");
  });

  it("30 days cross the end of summer time without losing an hour", () => {
    const window = resolveRange(
      { kind: "preset", preset: "30d" },
      new Date("2026-11-10T12:00:00Z"),
      BERLIN,
    );
    // 12 October is still summer time (UTC+2): local midnight is 22:00 UTC.
    expect(iso(window.from)).toBe("2026-10-11T22:00:00.000Z");
    expect(iso(window.to)).toBe("2026-11-10T23:00:00.000Z");
  });

  it("the season starts on 1 March of the running year", () => {
    const window = resolveRange({ kind: "preset", preset: "season" }, now, BERLIN);
    expect(iso(window.from)).toBe("2026-02-28T23:00:00.000Z");
    expect(seasonYear(now, BERLIN)).toBe(2026);
  });

  it("before March the season is last year's", () => {
    const january = new Date("2027-01-15T10:00:00Z");
    const window = resolveRange({ kind: "preset", preset: "season" }, january, BERLIN);
    expect(iso(window.from)).toBe("2026-02-28T23:00:00.000Z");
    expect(seasonYear(january, BERLIN)).toBe(2026);
  });

  it("a range of its own is read in the zone", () => {
    const window = resolveRange(
      {
        kind: "custom",
        from: { year: 2026, month: 7, day: 1, hour: 4 },
        to: { year: 2026, month: 7, day: 1, hour: 9 },
      },
      now,
      BERLIN,
    );
    expect(iso(window.from)).toBe("2026-07-01T02:00:00.000Z");
    expect(iso(window.to)).toBe("2026-07-01T07:00:00.000Z");
  });

  it("the day of another zone starts at another hour", () => {
    const window = resolveRange({ kind: "preset", preset: "today" }, now, "UTC");
    expect(iso(window.from)).toBe("2026-12-05T00:00:00.000Z");
  });
});

describe("bucketOf", () => {
  const at = (from: string, to: string) => ({ from: new Date(from), to: new Date(to) });

  it("draws a day in hours, a month in days and a season in weeks", () => {
    expect(bucketOf(at("2026-12-04T23:00:00Z", "2026-12-05T23:00:00Z"))).toBe("hour");
    expect(bucketOf(at("2026-11-05T23:00:00Z", "2026-12-05T23:00:00Z"))).toBe("day");
    expect(bucketOf(at("2026-02-28T23:00:00Z", "2026-12-05T23:00:00Z"))).toBe("week");
  });
});
