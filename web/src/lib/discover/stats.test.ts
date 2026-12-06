import { describe, expect, it } from "vitest";
import { hourProfile, total } from "./stats.ts";

describe("hourProfile", () => {
  it("sums the cells of every date into the 24 hours of a day", () => {
    const hours = hourProfile([
      { hour: 5, detection_count: 3 },
      { hour: 5, detection_count: 4 },
      { hour: 22, detection_count: 1 },
    ]);
    expect(hours).toHaveLength(24);
    expect(hours[5]).toBe(7);
    expect(hours[22]).toBe(1);
    expect(hours.reduce((sum, count) => sum + count, 0)).toBe(8);
  });

  it("is 24 zeros without cells, and leaves out an hour outside the day", () => {
    const zeros = Array.from({ length: 24 }, () => 0);
    expect(hourProfile([])).toEqual(zeros);
    expect(hourProfile([{ hour: 24, detection_count: 9 }])).toEqual(zeros);
  });
});

describe("total", () => {
  it("adds up the counts of a list", () => {
    expect(total([])).toBe(0);
    expect(total([{ detection_count: 2 }, { detection_count: 5 }])).toBe(7);
  });
});
