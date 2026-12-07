import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SETTLE_MS, SettlingSlider } from "./slider.svelte.ts";

/** A page with the floor at 0.65 that takes a chosen value only when told. */
function pageOf(start: number | null = null) {
  const page = { value: start, min: 0.65 };
  const onchange = vi.fn<(value: number | null) => void>();
  const slider = new SettlingSlider({
    value: () => page.value,
    min: () => page.min,
    onchange,
  });
  /** The address catches up with the last chosen value. */
  function arrive(): void {
    const last = onchange.mock.lastCall;
    if (last) page.value = last[0];
    slider.follow(page.value);
  }
  return { page, onchange, slider, arrive };
}

describe("the confidence slider", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("hands over the last of several key steps once, when they rest", () => {
    const { onchange, slider } = pageOf();
    for (const raw of [0.7, 0.75, 0.8]) {
      slider.input(raw);
      vi.advanceTimersByTime(SETTLE_MS - 1);
    }
    expect(onchange).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(onchange.mock.calls).toEqual([[0.8]]);
    vi.advanceTimersByTime(SETTLE_MS * 10);
    expect(onchange).toHaveBeenCalledTimes(1);
  });

  it("keeps the thumb where it was put until the page has caught up", () => {
    const { slider, arrive } = pageOf();
    slider.input(0.8);
    vi.advanceTimersByTime(SETTLE_MS);
    // Handed over; the address has not changed yet.
    expect(slider.position).toBe(0.8);
    arrive();
    expect(slider.moving).toBeUndefined();
    expect(slider.position).toBe(0.8);
  });

  it("hands over at once when a pointer lets go, and not again after the rest", () => {
    const { onchange, slider } = pageOf();
    slider.hold();
    slider.input(0.75);
    slider.input(0.9);
    slider.release(0.9);
    expect(onchange.mock.calls).toEqual([[0.9]]);
    // The change event after the release, and the rest, ask nothing more.
    slider.release(0.9);
    vi.advanceTimersByTime(SETTLE_MS * 2);
    expect(onchange).toHaveBeenCalledTimes(1);
  });

  it("keeps the thumb under a pointer that rests while it holds", () => {
    const { onchange, slider, arrive } = pageOf();
    slider.hold();
    slider.input(0.8);
    vi.advanceTimersByTime(SETTLE_MS);
    expect(onchange.mock.calls).toEqual([[0.8]]);
    slider.input(0.85);
    arrive();
    // Still held, and moved on: the thumb stays under the pointer.
    expect(slider.position).toBe(0.85);
    slider.release(0.85);
    expect(onchange.mock.calls).toEqual([[0.8], [0.85]]);
  });

  it("asks nothing when the pointer lets go where the value already is", () => {
    const { onchange, slider } = pageOf(0.8);
    slider.hold();
    slider.release(0.8);
    expect(onchange).not.toHaveBeenCalled();
    expect(slider.moving).toBeUndefined();
  });

  it("hands over null at the left end", () => {
    const { onchange, slider } = pageOf(0.8);
    slider.input(0.65);
    vi.advanceTimersByTime(SETTLE_MS);
    expect(onchange.mock.calls).toEqual([[null]]);
  });

  it("drops a step that has not rested when the slider leaves the page", () => {
    const { onchange, slider } = pageOf();
    slider.input(0.8);
    slider.stop();
    vi.advanceTimersByTime(SETTLE_MS * 2);
    expect(onchange).not.toHaveBeenCalled();
  });

  it("drops a step that has not rested when the page changes the value itself", () => {
    const { page, onchange, slider } = pageOf(0.8);
    slider.input(0.9);
    // Back in the browser: the address names another value.
    page.value = null;
    slider.follow(null);
    vi.advanceTimersByTime(SETTLE_MS * 2);
    expect(onchange).not.toHaveBeenCalled();
    expect(slider.position).toBe(0.65);
  });

  it("settles each step of assistive input after the rest, not at every one", () => {
    const { onchange, slider } = pageOf();
    // A click on the thumb without moving, then a screen reader's steps.
    slider.hold();
    slider.release(0.65);
    for (const raw of [0.7, 0.75]) {
      slider.input(raw);
      slider.release(raw);
    }
    vi.advanceTimersByTime(SETTLE_MS);
    expect(onchange.mock.calls).toEqual([[0.75]]);
  });
});
