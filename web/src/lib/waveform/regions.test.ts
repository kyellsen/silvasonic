import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import { MIN_STRETCH_S, stretchesOf, withAlpha } from "./regions.ts";

const RECORDING = { id: "rec-1", duration_s: 10 };
const START = Date.parse("2026-12-06T05:00:00Z");

function detection(id: string, offset: number, length: number, recording = "rec-1") {
  return {
    id,
    recording_id: recording,
    offset_s: offset,
    started_at: new Date(START + offset * 1000).toISOString(),
    ended_at: new Date(START + (offset + length) * 1000).toISOString(),
  } as Schemas["Detection"];
}

describe("the detections of a recording as stretches of it", () => {
  it("lies where the detection lies, in order of its start", () => {
    const found = stretchesOf([detection("b", 6, 3), detection("a", 1.5, 3)], RECORDING);
    expect(found.map(({ id, start, end }) => ({ id, start, end }))).toEqual([
      { id: "a", start: 1.5, end: 4.5 },
      { id: "b", start: 6, end: 9 },
    ]);
  });

  it("is clamped to the recording, and never of no length", () => {
    const found = stretchesOf(
      [detection("late", 9, 3), detection("point", 4, 0), detection("past", 12, 3)],
      RECORDING,
    );
    expect(found.map(({ id, start, end }) => ({ id, start, end }))).toEqual([
      { id: "point", start: 4, end: 4 + MIN_STRETCH_S },
      { id: "late", start: 9, end: 10 },
      { id: "past", start: 10 - MIN_STRETCH_S, end: 10 },
    ]);
  });

  it("leaves out what belongs to another recording, and a recording of no length", () => {
    expect(stretchesOf([detection("x", 1, 3, "rec-2")], RECORDING)).toEqual([]);
    expect(stretchesOf([detection("a", 0, 3)], { id: "rec-1", duration_s: 0 })).toEqual([]);
  });
});

describe("a token colour with an opacity", () => {
  it("is the colour with its alpha as a byte", () => {
    expect(withAlpha("#840074", 0.2)).toBe("#84007433");
    expect(withAlpha("#840074", 2)).toBe("#840074ff");
  });
});
