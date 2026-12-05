import { describe, expect, it } from "vitest";
import { moveMark } from "./marks.ts";

describe("moveMark", () => {
  it("steps along a row and stops at its ends", () => {
    expect(moveMark("ArrowRight", 0, 24, 24)).toBe(1);
    expect(moveMark("ArrowRight", 23, 24, 24)).toBe(23);
    expect(moveMark("ArrowLeft", 0, 24, 24)).toBe(0);
  });

  it("steps between the rows of a grid", () => {
    expect(moveMark("ArrowDown", 5, 72, 24)).toBe(29);
    expect(moveMark("ArrowUp", 29, 72, 24)).toBe(5);
    expect(moveMark("ArrowUp", 5, 72, 24)).toBe(5);
    expect(moveMark("ArrowDown", 60, 72, 24)).toBe(60);
  });

  it("jumps to the first and the last mark", () => {
    expect(moveMark("Home", 17, 24, 24)).toBe(0);
    expect(moveMark("End", 17, 24, 24)).toBe(23);
  });

  it("ignores other keys and an empty chart", () => {
    expect(moveMark("a", 3, 24, 24)).toBeNull();
    expect(moveMark("ArrowRight", 0, 0, 24)).toBeNull();
  });
});
