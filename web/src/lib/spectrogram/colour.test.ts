import { describe, expect, it } from "vitest";
import { colourise, greyToDbfs, levelsOf, ramp, ticks, topFrequency } from "./colour.ts";

function image(greys: number[]): Uint8ClampedArray {
  return new Uint8ClampedArray(greys.flatMap((grey) => [grey, grey, grey, 255]));
}

describe("greyToDbfs", () => {
  it("inverts the contract's mapping", () => {
    expect(greyToDbfs(0)).toBe(-120);
    expect(greyToDbfs(255)).toBe(0);
    expect(greyToDbfs(127.5)).toBe(-60);
  });
});

describe("ramp", () => {
  const table = ramp(["#000000", "#ff0000", "#ffffff"]);

  it("runs through the colours of the scale", () => {
    expect([...table.slice(255 * 4, 255 * 4 + 3)]).toEqual([255, 255, 255]);
    expect(table[128 * 4]).toBe(255);
    expect(table[128 * 4 + 1]).toBeLessThan(5);
  });

  it("is transparent at its low end and opaque from an eighth on", () => {
    expect(table[3]).toBe(0);
    expect(table[32 * 4 + 3]).toBe(255);
  });
});

describe("levelsOf", () => {
  it("spans the median to the loudest of the image", () => {
    const greys = [
      ...Array.from({ length: 900 }, () => 40),
      ...Array.from({ length: 100 }, () => 160),
    ];
    expect(levelsOf(image(greys))).toEqual({ low: 40, high: 160 });
  });

  it("keeps a least spread for an image without content", () => {
    expect(levelsOf(image(Array.from({ length: 100 }, () => 30)))).toEqual({ low: 30, high: 51 });
  });
});

describe("colourise", () => {
  it("gives the low end and below the first colour and the high end the last", () => {
    const pixels = image([10, 40, 160, 250]);
    colourise(pixels, ramp(["#000000", "#ffffff"]), { low: 40, high: 160 });
    expect(pixels[3]).toBe(0);
    expect(pixels[4 + 3]).toBe(0);
    expect([...pixels.slice(8, 12)]).toEqual([255, 255, 255, 255]);
    expect([...pixels.slice(12, 16)]).toEqual([255, 255, 255, 255]);
  });
});

describe("the axes", () => {
  it("end at the Nyquist frequency, or at the top of the bat range", () => {
    expect(topFrequency(48_000)).toBe(24_000);
    expect(topFrequency(384_000)).toBe(150_000);
  });

  it("have evenly spaced ticks", () => {
    expect(ticks(0, 10, 5)).toEqual([0, 2.5, 5, 7.5, 10]);
  });
});
