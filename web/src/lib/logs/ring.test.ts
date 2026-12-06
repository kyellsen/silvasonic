import { describe, expect, it } from "vitest";
import { RingBuffer } from "./ring.ts";

describe("RingBuffer", () => {
  it("keeps the newest items, oldest first, and never more than its capacity", () => {
    const buffer = new RingBuffer<number>(500);
    for (let i = 0; i < 1200; i += 1) buffer.push(i);
    const items = buffer.toArray();
    expect(buffer.size).toBe(500);
    expect(items).toHaveLength(500);
    expect(items[0]).toBe(700);
    expect(items.at(-1)).toBe(1199);
  });

  it("holds fewer items until it is full", () => {
    const buffer = new RingBuffer<string>(3);
    buffer.push("a");
    buffer.push("b");
    expect(buffer.toArray()).toEqual(["a", "b"]);
    buffer.push("c");
    buffer.push("d");
    expect(buffer.toArray()).toEqual(["b", "c", "d"]);
  });

  it("empties and fills again", () => {
    const buffer = new RingBuffer<number>(2);
    buffer.push(1);
    buffer.push(2);
    buffer.push(3);
    buffer.clear();
    expect(buffer.size).toBe(0);
    expect(buffer.toArray()).toEqual([]);
    buffer.push(4);
    expect(buffer.toArray()).toEqual([4]);
  });

  it("refuses a capacity that is not a positive whole number", () => {
    expect(() => new RingBuffer(0)).toThrow(RangeError);
    expect(() => new RingBuffer(1.5)).toThrow(RangeError);
  });
});
