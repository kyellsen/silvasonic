// Detection timeline buckets accepted by `getFleetDetectionTimeline`
// (`GET /stations/{station_id}/stats/detections/timeline`, fleet-openapi.yaml).
// Stage 1 keeps daily counts only (`bucket: "day"`; any other value answers 422
// `not_supported`), so the picker stays hidden until the contract adds another bucket.
import { oneOf, put } from "#lib/api/address.ts";
import type { operations } from "#lib/api/fleet-schema.d.ts";
import { m } from "#lib/paraglide/messages.js";
import type { Params } from "#lib/range/range.ts";

/** The exact bucket values accepted by `getFleetDetectionTimeline` in the generated contract. */
export type FleetTimelineBucket =
  operations["getFleetDetectionTimeline"]["parameters"]["query"]["bucket"];

/** Bucket sizes the fleet API accepts today, in display order. */
export const FLEET_TIMELINE_BUCKETS = ["day"] as const satisfies readonly FleetTimelineBucket[];

/** Whether the UI should show a bucket selector (only when the operation accepts more than one). */
export function shouldShowBucketPicker(
  buckets: readonly string[] = FLEET_TIMELINE_BUCKETS,
): boolean {
  return buckets.length > 1;
}

/** Reads the requested bucket from URL params, defaulting to the first accepted bucket (`"day"`). */
export function timelineBucketOf<B extends string = FleetTimelineBucket>(
  params: Params,
  buckets: readonly [B, ...B[]] = FLEET_TIMELINE_BUCKETS as unknown as readonly [B, ...B[]],
): B {
  return oneOf(buckets, params.get("bucket"), buckets[0]);
}

/** Writes the chosen bucket into URL params (omitting the default `"day"`), keeping all other params. */
export function withTimelineBucket(params: Params, bucket: string): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  put(next, "bucket", bucket === FLEET_TIMELINE_BUCKETS[0] ? null : bucket);
  return next;
}

/** Plain label for a fleet timeline bucket; unknown values pass through as sent. */
export function timelineBucketLabel(bucket: string): string {
  if (bucket === "day") return m.fc_timeline_bucket_day();
  return bucket;
}
