import { describe, expect, it } from "vitest";
import {
  ceilHour,
  formatWall,
  offsetMs,
  parseWall,
  startOfDay,
  wallTime,
  zonedTime,
} from "./zone.ts";

describe("zone arithmetic", () => {
  it("reads the wall time of an instant", () => {
    expect(wallTime(new Date("2026-07-01T22:30:00Z"), "Europe/Berlin")).toEqual({
      year: 2026,
      month: 7,
      day: 2,
      hour: 0,
    });
  });

  it("knows summer and winter offsets", () => {
    expect(offsetMs(new Date("2026-07-01T12:00:00Z"), "Europe/Berlin")).toBe(2 * 3_600_000);
    expect(offsetMs(new Date("2026-12-01T12:00:00Z"), "Europe/Berlin")).toBe(3_600_000);
  });

  it("turns a wall time back into its instant", () => {
    const wall = { year: 2026, month: 3, day: 29, hour: 12 };
    expect(zonedTime(wall, "Europe/Berlin").toISOString()).toBe("2026-03-29T10:00:00.000Z");
  });

  it("rolls a day out of range over into the next month", () => {
    const wall = { year: 2026, month: 12, day: 32, hour: 0 };
    expect(zonedTime(wall, "UTC").toISOString()).toBe("2027-01-01T00:00:00.000Z");
  });

  it("finds the start of a day on which the clocks change", () => {
    // 25 October 2026: summer time ends; the day starts at UTC+2.
    expect(startOfDay(new Date("2026-10-25T15:00:00Z"), "Europe/Berlin").toISOString()).toBe(
      "2026-10-24T22:00:00.000Z",
    );
  });

  it("rounds up to the next whole hour and keeps a whole hour", () => {
    expect(ceilHour(new Date("2026-12-05T13:20:00Z")).toISOString()).toBe(
      "2026-12-05T14:00:00.000Z",
    );
    expect(ceilHour(new Date("2026-12-05T13:00:00Z")).toISOString()).toBe(
      "2026-12-05T13:00:00.000Z",
    );
  });

  it("writes and reads the notation of a datetime-local field", () => {
    expect(formatWall({ year: 2026, month: 1, day: 5, hour: 7 })).toBe("2026-01-05T07:00");
    expect(parseWall("2026-01-05T07:45")).toEqual({ year: 2026, month: 1, day: 5, hour: 7 });
    expect(parseWall("2026-13-05T07:00")).toBeNull();
    expect(parseWall("yesterday")).toBeNull();
  });
});
