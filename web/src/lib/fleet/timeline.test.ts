import { describe, expect, expectTypeOf, it } from "vitest";
import {
  FLEET_TIMELINE_BUCKETS,
  type FleetTimelineBucket,
  shouldShowBucketPicker,
  timelineBucketLabel,
  timelineBucketOf,
  withTimelineBucket,
} from "./timeline.ts";

describe("fleet detection timeline buckets", () => {
  it("matches the generated Fleet API contract (Stage 1 accepts day only)", () => {
    expectTypeOf<FleetTimelineBucket>().toEqualTypeOf<"day">();
    expect(FLEET_TIMELINE_BUCKETS).toEqual(["day"]);
    expect(shouldShowBucketPicker()).toBe(false);
    expect(shouldShowBucketPicker(["day", "hour"])).toBe(true);
  });

  it("resolves URL bucket parameters safely against accepted buckets", () => {
    expect(timelineBucketOf(new URLSearchParams())).toBe("day");
    expect(timelineBucketOf(new URLSearchParams("bucket=hour"))).toBe("day");
    expect(timelineBucketOf(new URLSearchParams("bucket=hour"), ["day", "hour"])).toBe("hour");
    expect(
      withTimelineBucket(new URLSearchParams("alerts=all&bucket=hour"), "day").toString(),
    ).toBe("alerts=all");
    expect(withTimelineBucket(new URLSearchParams("alerts=all"), "hour").toString()).toBe(
      "alerts=all&bucket=hour",
    );
  });

  it("labels known buckets and passes unknown ones through", () => {
    expect(timelineBucketLabel("day")).toBe("Day");
    expect(timelineBucketLabel("hour")).toBe("hour");
  });
});
