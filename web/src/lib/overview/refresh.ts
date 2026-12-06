// How often the Overview reads its cards again while the window stays the
// same. The clock ticks once a minute (routes/+layout.svelte); a window cut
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
