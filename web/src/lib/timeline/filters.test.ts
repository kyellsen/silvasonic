import { describe, expect, it } from "vitest";
import {
  type Filters,
  filtersKey,
  matchesDuration,
  NO_FILTERS,
  narrows,
  parseFilters,
  requestFiltersKey,
  stateQueryParams,
  withFilters,
} from "./filters.ts";

const MICROPHONE = "01a24748-6e56-724d-ba76-b61faa8110ca";

function parse(search: string): Filters {
  return parseFilters(new URLSearchParams(search));
}

describe("the filters of the recordings list", () => {
  it("are none in an address without one", () => {
    expect(parse("range=7d")).toEqual(NO_FILTERS);
  });

  it("are read from the address", () => {
    expect(
      parse(
        `microphone=${MICROPHONE}&duration=short&state=deleted&detections=1&activity=bats&sort=oldest`,
      ),
    ).toEqual({
      microphone: MICROPHONE,
      duration: "short",
      state: "deleted",
      detections: true,
      ultrasound: true,
      sort: "oldest",
    });
  });

  it("take what cannot be read as no filter", () => {
    // `sort=confidence` is an order of Discover, which shares the parameter name.
    expect(
      parse(
        "microphone=1&duration=tiny&state=bogus&detections=yes&activity=birdnet&sort=confidence",
      ),
    ).toEqual(NO_FILTERS);
  });

  it("are written beside the range and removed again", () => {
    const params = new URLSearchParams("range=7d");
    const filters: Filters = {
      microphone: MICROPHONE,
      duration: "standard",
      state: "unsynced",
      detections: true,
      ultrasound: true,
      sort: "oldest",
    };
    const written = withFilters(params, filters);
    expect(written.toString()).toBe(
      `range=7d&microphone=${MICROPHONE}&duration=standard&state=unsynced&detections=1&activity=bats&sort=oldest`,
    );
    expect(parseFilters(written)).toEqual(filters);
    expect(withFilters(written, NO_FILTERS).toString()).toBe("range=7d");
  });

  it("have a key that changes with each of them", () => {
    const keys = new Set([
      filtersKey(NO_FILTERS),
      filtersKey({ ...NO_FILTERS, microphone: MICROPHONE }),
      filtersKey({ ...NO_FILTERS, duration: "short" }),
      filtersKey({ ...NO_FILTERS, state: "uploaded" }),
      filtersKey({ ...NO_FILTERS, detections: true }),
      filtersKey({ ...NO_FILTERS, ultrasound: true }),
      filtersKey({ ...NO_FILTERS, sort: "oldest" }),
    ]);
    expect(keys.size).toBe(7);

    // Duration is applied client-side and does not change the server request key
    expect(requestFiltersKey(NO_FILTERS)).toBe(
      requestFiltersKey({ ...NO_FILTERS, duration: "long" }),
    );
    expect(requestFiltersKey(NO_FILTERS)).not.toBe(
      requestFiltersKey({ ...NO_FILTERS, state: "deleted" }),
    );
  });

  it("narrow the list by anything but the order", () => {
    expect(narrows(NO_FILTERS)).toBe(false);
    expect(narrows({ ...NO_FILTERS, sort: "oldest" })).toBe(false);
    expect(narrows({ ...NO_FILTERS, detections: true })).toBe(true);
    expect(narrows({ ...NO_FILTERS, ultrasound: true })).toBe(true);
    expect(narrows({ ...NO_FILTERS, microphone: MICROPHONE })).toBe(true);
    expect(narrows({ ...NO_FILTERS, duration: "short" })).toBe(true);
    expect(narrows({ ...NO_FILTERS, state: "uploaded" })).toBe(true);
  });

  it("maps recording states to GET /recordings query parameters", () => {
    expect(stateQueryParams("all")).toEqual({});
    expect(stateQueryParams("uploaded")).toEqual({ uploaded: true });
    expect(stateQueryParams("not_uploaded")).toEqual({ uploaded: false });
    expect(stateQueryParams("deleted")).toEqual({ deleted: "only" });
    expect(stateQueryParams("with_deleted")).toEqual({ deleted: "include" });
    expect(stateQueryParams("unsynced")).toEqual({ clock_synced: false });
  });

  it("matches recording durations against buckets", () => {
    expect(matchesDuration(5.3, null)).toBe(true);
    expect(matchesDuration(5.3, "short")).toBe(true);
    expect(matchesDuration(10, "short")).toBe(false);
    expect(matchesDuration(10, "standard")).toBe(true);
    expect(matchesDuration(30, "standard")).toBe(true);
    expect(matchesDuration(30.1, "standard")).toBe(false);
    expect(matchesDuration(30.1, "long")).toBe(true);
    expect(matchesDuration(30, "long")).toBe(false);
  });
});
