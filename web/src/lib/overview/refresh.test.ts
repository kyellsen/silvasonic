import { describe, expect, it } from "vitest";
import { refreshDue, refreshEvery } from "./refresh.ts";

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
