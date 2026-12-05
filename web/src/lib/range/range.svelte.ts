// The time range bound to the router (web_interface_shell.md §5): the address
// holds it, so it survives a change of page and a link reproduces the view.
// Pages read `range.window`; the header sets it with `range.set`.

import { station } from "#lib/shell/station.svelte.ts";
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

/** The zone of the device the page is read on. */
export const DEVICE_ZONE = Intl.DateTimeFormat().resolvedOptions().timeZone;

/** A zone the browser can reckon in, or null. */
function known(zone: string | null | undefined): string | null {
  if (!zone) return null;
  try {
    new Intl.DateTimeFormat("en", { timeZone: zone });
    return zone;
  } catch {
    return null;
  }
}

class RangeState {
  /** The clock the presets are resolved at; `tick()` moves it. */
  now = $state(new Date());
  /** The preset a range of its own returns to. */
  lastPreset = $state<Preset>(DEFAULT_PRESET);

  /**
   * The zone times are shown and days are cut in: the station's own, so that
   * a day is the station's day wherever it is read. While the station has
   * none (`timezone` is null until it is set) or is not read yet, the
   * device's; `ZoneNote` says which one it is.
   */
  readonly zone: string = $derived(known(station.identity.data?.timezone) ?? DEVICE_ZONE);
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
