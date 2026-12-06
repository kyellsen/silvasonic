// How often a page of figures (the Overview, Discover › Statistics) reads its
// cards again while the window stays the same. The clock ticks once a minute (routes/+layout.svelte); a window cut
// into hours gets a new figure every minute, but one cut into days barely
// moves between two ticks, while a long window costs the station most to
// count (recording coverage over a season: minutes of a Pi's half core).
import type { Bucket } from "#lib/range/range.ts";

const MINUTE_MS = 60_000;

/** The pause between two reads of the same window. */
export function refreshEvery(bucket: Bucket): number {
  return bucket === "hour" ? MINUTE_MS : 15 * MINUTE_MS;
}

/** A tick can come a little early; a read this close to due counts as due. */
const SLACK_MS = 5_000;

/**
 * Whether the Overview reads the same window again at `now`: only for a page
 * someone can see, and only once the pause of its bucket has passed since
 * the last read.
 */
export function refreshDue(
  bucket: Bucket,
  lastRead: number,
  now: number,
  visible: boolean,
): boolean {
  return visible && now - lastRead >= refreshEvery(bucket) - SLACK_MS;
}

/** What a page of figures does at a tick of the clock. */
export type Reading = "anew" | "again" | null;

/**
 * The reads of a page of figures over the ticks of the clock: `anew` when
 * what the page shows changes (`key`: the window, a group), `again` for the
 * same once the pause of its bucket has passed and only while the page can
 * be seen, `null` otherwise. One per page, kept across its ticks.
 */
export class ReadPace {
  #key: string | null = null;
  #at = 0;

  next(key: string, bucket: Bucket, now: number, visible: boolean): Reading {
    if (key !== this.#key) {
      this.#key = key;
      this.#at = now;
      return "anew";
    }
    if (!refreshDue(bucket, this.#at, now, visible)) return null;
    this.#at = now;
    return "again";
  }
}
