import { describe, expect, it } from "vitest";
import { ReadPace, refreshDue, refreshEvery } from "./refresh.ts";

const MINUTE = 60_000;

describe("the Overview's pause between two reads of one window", () => {
  it("is a minute for hours and a quarter of an hour for days and weeks", () => {
    expect(refreshEvery("hour")).toBe(MINUTE);
    expect(refreshEvery("day")).toBe(15 * MINUTE);
    expect(refreshEvery("week")).toBe(15 * MINUTE);
  });

  it("is due at the tick that ends it, even a little early", () => {
    expect(refreshDue("hour", 0, MINUTE - 2_000, true)).toBe(true);
    expect(refreshDue("hour", 0, 30_000, true)).toBe(false);
    expect(refreshDue("day", 0, MINUTE, true)).toBe(false);
    expect(refreshDue("day", 0, 15 * MINUTE, true)).toBe(true);
  });

  it("never comes for a page nobody can see", () => {
    expect(refreshDue("hour", 0, 60 * MINUTE, false)).toBe(false);
  });
});

describe("the reads of a page over the ticks of the clock", () => {
  it("reads anew for another key, again once the pause has passed, else not", () => {
    const pace = new ReadPace();
    expect(pace.next("today", "hour", 0, true)).toBe("anew");
    expect(pace.next("today", "hour", 30_000, true)).toBeNull();
    expect(pace.next("today", "hour", MINUTE, true)).toBe("again");
    // The pause counts from the last read, not from the first.
    expect(pace.next("today", "hour", MINUTE + 30_000, true)).toBeNull();
    expect(pace.next("today|bats", "hour", MINUTE + 31_000, true)).toBe("anew");
  });

  it("reads nothing again for a hidden page, and anew all the same", () => {
    const pace = new ReadPace();
    pace.next("season", "week", 0, true);
    expect(pace.next("season", "week", 60 * MINUTE, false)).toBeNull();
    expect(pace.next("season", "week", 60 * MINUTE, true)).toBe("again");
    expect(pace.next("7d", "day", 61 * MINUTE, false)).toBe("anew");
  });
});
