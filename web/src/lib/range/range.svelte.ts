// The time range bound to the router (web_interface_shell.md §5): the address
// holds it, so it survives a change of page and a link reproduces the view.
// Pages read `range.window`; the header sets it with `range.set`.
import { goto } from "$app/navigation";
import { page } from "$app/state";
import {
  type Bucket,
  bucketOf,
  DEFAULT_PRESET,
  type Preset,
  parseRange,
  type RangeChoice,
  rangeSearch,
  resolveRange,
  type TimeWindow,
  windowWalls,
  withRange,
} from "./range.ts";

/**
 * The zone times are shown and days are cut in: the browser's. The station's
 * own zone is `UTC` until it is a setting (services/api README); once
 * `PATCH /station` exists this returns the station's zone instead, so that a
 * day is the station's day wherever it is read.
 */
export function displayZone(): string {
  return Intl.DateTimeFormat().resolvedOptions().timeZone;
}

class RangeState {
  /** The clock the presets are resolved at; `tick()` moves it. */
  now = $state(new Date());
  /** The preset a range of its own returns to. */
  lastPreset = $state<Preset>(DEFAULT_PRESET);

  readonly zone = displayZone();
  readonly choice: RangeChoice = $derived(parseRange(page.url.searchParams));
  readonly window: TimeWindow = $derived(resolveRange(this.choice, this.now, this.zone));
  readonly bucket: Bucket = $derived(bucketOf(this.window));
  /** Changes exactly when the window does; an effect that reads it reloads its card. */
  readonly key: string = $derived(
    `${this.window.from.toISOString()}/${this.window.to.toISOString()}`,
  );

  /** Moves the clock; the window changes only when an hour or a day has turned. */
  tick(): void {
    this.now = new Date();
  }

  /** Sets the range for all pages by rewriting the address. */
  set(choice: RangeChoice): void {
    if (choice.kind === "preset") this.lastPreset = choice.preset;
    const search = withRange(page.url.searchParams, choice).toString();
    void goto(`${page.url.pathname}${search === "" ? "" : `?${search}`}`, {
      // Scroll position and focus stay where they are: the page is the same.
      reset: false,
    });
  }

  /** Makes a window the range, such as an hour of the heat map (*set as range*). */
  setWindow(window: TimeWindow): void {
    this.set({ kind: "custom", ...windowWalls(window, this.zone) });
  }

  /** A link to another page that keeps the range. */
  href(path: string): string {
    return `${path}${rangeSearch(page.url.searchParams)}`;
  }
}

/** The app's one time range. */
export const range = new RangeState();
