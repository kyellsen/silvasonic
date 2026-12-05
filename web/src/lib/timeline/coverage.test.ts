import { describe, expect, it } from "vitest";
import { coverageGrid, coveragePercent } from "./coverage.ts";

const ZONE = "Europe/Berlin";
const A = "01a24748-a3ed-7e11-8048-b9c8d01814e4";
const B = "01a2474a-cb47-73f8-abc8-1d8bec70f970";

const window = { from: new Date("2026-12-05T16:00:00Z"), to: new Date("2026-12-05T20:00:00Z") };

function item(microphone_id: string, start: string, recorded_s: number, gap_count: number) {
  return { start, microphone_id, recorded_s, expected_s: 3600, gap_count };
}

describe("coverageGrid", () => {
  const grid = coverageGrid(
    [
      item(B, "2026-12-05T17:00:00Z", 3600, 0),
      item(A, "2026-12-05T17:00:00Z", 146.7, 2),
      item(A, "2026-12-05T18:00:00Z", 0, 1),
    ],
    [A, B],
    window,
    "hour",
    ZONE,
  );

  it("has a column per hour of the range and a row per expected microphone, in the station's order", () => {
    expect(grid.starts).toHaveLength(4);
    expect(grid.rows.map((row) => row.microphoneId)).toEqual([A, B]);
    expect(grid.rows.every((row) => row.cells.length === 4)).toBe(true);
  });

  it("tells complete, with gaps, not recorded and not expected apart", () => {
    expect(grid.rows[0]?.cells.map((cell) => cell.state)).toEqual(["idle", "gaps", "none", "idle"]);
    expect(grid.rows[1]?.cells.map((cell) => cell.state)).toEqual([
      "idle",
      "complete",
      "idle",
      "idle",
    ]);
  });

  it("gives every cell its hour", () => {
    const cell = grid.rows[0]?.cells[1];
    expect(cell?.window.from.toISOString()).toBe("2026-12-05T17:00:00.000Z");
    expect(cell?.window.to.toISOString()).toBe("2026-12-05T18:00:00.000Z");
    expect(grid.rows[0]?.cells[3]?.window.to).toEqual(window.to);
  });

  it("cuts days at the zone's midnight", () => {
    const days = coverageGrid(
      [{ ...item(A, "2026-12-04T23:00:00Z", 43_200, 3), expected_s: 86_400 }],
      [A],
      { from: new Date("2026-12-03T23:00:00Z"), to: new Date("2026-12-05T23:00:00Z") },
      "day",
      ZONE,
    );
    expect(days.starts.map((start) => start.toISOString())).toEqual([
      "2026-12-03T23:00:00.000Z",
      "2026-12-04T23:00:00.000Z",
    ]);
    expect(days.rows[0]?.cells.map((cell) => cell.state)).toEqual(["idle", "gaps"]);
  });

  it("keeps a microphone the station no longer lists, and leaves out one without expectation", () => {
    const other = coverageGrid([item(B, "2026-12-05T17:00:00Z", 10, 1)], [A], window, "hour", ZONE);
    expect(other.rows.map((row) => row.microphoneId)).toEqual([B]);
  });
});

describe("coveragePercent", () => {
  it("is the recorded share of the expected time", () => {
    expect(coveragePercent({ recordedS: 900, expectedS: 3600 })).toBe(25);
    expect(coveragePercent({ recordedS: 3601, expectedS: 3600 })).toBe(100);
  });

  it("is nothing where nothing was expected", () => {
    expect(coveragePercent({ recordedS: 0, expectedS: 0 })).toBeNull();
  });
});
