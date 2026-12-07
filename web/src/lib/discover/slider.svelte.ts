// When the confidence slider hands its value to the page, kept apart from
// the component so it can be tested with fake timers.
//
// A held pointer settles when it lets go; a step that rests SETTLE_MS settles
// too, a pointer still holding the thumb included; keys and assistive input
// settle SETTLE_MS after the last step, not at every one. The thumb stays
// where it was put until the page's value has caught up with what was
// handed over, so it never jumps back while the address changes. A value
// the page changes on its own (Back, a link) drops a step that has not
// settled.
import { roundConfidence } from "./filters.ts";

/** How long the slider rests before the list is read again. */
export const SETTLE_MS = 300;

export interface SliderPage {
  /** The least confidence in force, or null for all detections. */
  value: () => number | null;
  /** The slider's left end, which stands for all detections. */
  min: () => number;
  /** Called with the chosen least confidence, null for all. */
  onchange: (value: number | null) => void;
}

export class SettlingSlider {
  /** Where the thumb stands while it moves or the page catches up; undefined follows the page. */
  moving = $state<number | undefined>(undefined);
  #page: SliderPage;
  /** The value handed to the page that it has not shown yet. */
  #sent: number | null | undefined = undefined;
  #timer: ReturnType<typeof setTimeout> | undefined = undefined;
  /** A pointer holds the thumb. */
  #held = false;
  /** The page's value as last seen. */
  #seen: number | null;

  constructor(page: SliderPage) {
    this.#page = page;
    this.#seen = page.value();
  }

  /** Where the thumb stands. */
  get position(): number {
    return this.moving ?? this.#page.value() ?? this.#page.min();
  }

  /** The least confidence a position stands for: null at the left end. */
  chosen(raw: number): number | null {
    const next = roundConfidence(raw);
    return next <= this.#page.min() + 1e-9 ? null : next;
  }

  /** The thumb moved, by pointer, key or assistive input. */
  input(raw: number): void {
    this.moving = Math.max(roundConfidence(raw), this.#page.min());
    clearTimeout(this.#timer);
    this.#timer = setTimeout(() => {
      this.#timer = undefined;
      this.#settle(raw);
    }, SETTLE_MS);
  }

  /** A pointer took the thumb. */
  hold(): void {
    this.#held = true;
  }

  /** The pointer let go (or was cancelled): what it chose settles at once. */
  release(raw: number): void {
    if (!this.#held) return;
    this.#held = false;
    clearTimeout(this.#timer);
    this.#timer = undefined;
    this.#settle(raw);
  }

  /** The page's value, after every change of it. */
  follow(value: number | null): void {
    if (this.#sent !== undefined && value === this.#sent) {
      this.#sent = undefined;
      if (!this.#held && this.#timer === undefined) this.moving = undefined;
    } else if (value !== this.#seen) {
      // Changed by the page itself: a step still waiting is dropped.
      this.stop();
      this.#sent = undefined;
      this.moving = undefined;
    }
    this.#seen = value;
  }

  /** The slider leaves the page: nothing settles afterwards. */
  stop(): void {
    clearTimeout(this.#timer);
    this.#timer = undefined;
  }

  #settle(raw: number): void {
    const next = this.chosen(raw);
    const current = this.#sent !== undefined ? this.#sent : this.#page.value();
    if (next !== current) {
      this.#sent = next;
      this.#page.onchange(next);
    } else if (this.#sent === undefined && !this.#held) {
      this.moving = undefined;
    }
  }
}
