import { describe, expect, it } from "vitest";
import { bucketStarts, dayStarts, heatGrid, sumCoverage, timelineBars } from "./buckets.ts";

const BERLIN = "Europe/Berlin";
const today = { from: new Date("2026-12-04T23:00:00Z"), to: new Date("2026-12-05T23:00:00Z") };
const week = { from: new Date("2026-11-28T23:00:00Z"), to: new Date("2026-12-05T23:00:00Z") };

describe("bucketStarts", () => {
  it("cuts a day into 24 hours", () => {
    const starts = bucketStarts(today, "hour", BERLIN);
    expect(starts).toHaveLength(24);
    expect(starts[0]?.toISOString()).toBe("2026-12-04T23:00:00.000Z");
  });

  it("cuts seven days into local days", () => {
    expect(dayStarts(week, BERLIN).map((day) => day.toISOString())).toEqual([
      "2026-11-28T23:00:00.000Z",
      "2026-11-29T23:00:00.000Z",
      "2026-11-30T23:00:00.000Z",
      "2026-12-01T23:00:00.000Z",
      "2026-12-02T23:00:00.000Z",
      "2026-12-03T23:00:00.000Z",
      "2026-12-04T23:00:00.000Z",
    ]);
  });

  it("starts weeks on Monday, the first one before the window", () => {
    // 29 November 2026 is a Sunday; its week starts on Monday 23 November.
    const starts = bucketStarts(week, "week", BERLIN);
    expect(starts.map((start) => start.toISOString())).toEqual([
      "2026-11-22T23:00:00.000Z",
      "2026-11-29T23:00:00.000Z",
    ]);
  });

  it("keeps a day of 25 hours whole when the clocks go back", () => {
    const window = { from: new Date("2026-10-24T22:00:00Z"), to: new Date("2026-10-25T23:00:00Z") };
    expect(bucketStarts(window, "hour", BERLIN)).toHaveLength(25);
    expect(dayStarts(window, BERLIN)).toHaveLength(1);
  });
});

describe("timelineBars", () => {
  it("fills the hours the API left out with zero", () => {
    const bars = timelineBars(
      [{ start: "2026-12-05T06:00:00Z", detection_count: 12, species_count: 4 }],
      today,
      "hour",
      BERLIN,
    );
    expect(bars).toHaveLength(24);
    expect(bars[7]).toEqual({
      window: { from: new Date("2026-12-05T06:00:00Z"), to: new Date("2026-12-05T07:00:00Z") },
      detectionCount: 12,
      speciesCount: 4,
    });
    expect(bars[0]?.detectionCount).toBe(0);
    expect(bars[23]?.window.to.toISOString()).toBe("2026-12-05T23:00:00.000Z");
  });
});

describe("heatGrid", () => {
  it("lays a day out as a strip of 24 hours", () => {
    const grid = heatGrid([{ date: "2026-12-05", hour: 7, detection_count: 9 }], today, BERLIN);
    expect(grid.orientation).toBe("hours-across");
    expect(grid.columns).toBe(24);
    expect(grid.cells).toHaveLength(24);
    expect(grid.cells[7]).toMatchObject({ x: 7, y: 0, detectionCount: 9 });
    expect(grid.cells[7]?.window.from.toISOString()).toBe("2026-12-05T06:00:00.000Z");
    expect(grid.max).toBe(9);
  });

  it("turns a week: days across, hours down", () => {
    const grid = heatGrid([{ date: "2026-11-30", hour: 5, detection_count: 3 }], week, BERLIN);
    expect(grid.orientation).toBe("days-across");
    expect(grid.columns).toBe(7);
    expect(grid.cells).toHaveLength(7 * 24);
    // Row 5 (05:00), column 1 (30 November).
    expect(grid.cells[5 * 7 + 1]).toMatchObject({ x: 1, y: 5, detectionCount: 3 });
  });

  it("has a scale even without detections", () => {
    expect(heatGrid([], today, BERLIN).max).toBe(1);
  });
});

describe("sumCoverage", () => {
  it("adds the buckets of every microphone", () => {
    expect(
      sumCoverage([
        { recorded_s: 3500, expected_s: 3600, gap_count: 1 },
        { recorded_s: 3600, expected_s: 3600, gap_count: 0 },
      ]),
    ).toEqual({ recordedS: 7100, expectedS: 7200, gapCount: 1 });
  });
});
