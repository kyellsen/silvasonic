import { describe, expect, it } from "vitest";
import {
  type Filters,
  filtersKey,
  NO_FILTERS,
  narrows,
  parseFilters,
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
    expect(parse(`microphone=${MICROPHONE}&detections=1&activity=bats&sort=oldest`)).toEqual({
      microphone: MICROPHONE,
      detections: true,
      ultrasound: true,
      sort: "oldest",
    });
  });

  it("take what cannot be read as no filter", () => {
    // `sort=confidence` is an order of Discover, which shares the parameter name.
    expect(parse("microphone=1&detections=yes&activity=birdnet&sort=confidence")).toEqual(
      NO_FILTERS,
    );
  });

  it("are written beside the range and removed again", () => {
    const params = new URLSearchParams("range=7d");
    const filters: Filters = {
      microphone: MICROPHONE,
      detections: true,
      ultrasound: true,
      sort: "oldest",
    };
    const written = withFilters(params, filters);
    expect(written.toString()).toBe(
      `range=7d&microphone=${MICROPHONE}&detections=1&activity=bats&sort=oldest`,
    );
    expect(parseFilters(written)).toEqual(filters);
    expect(withFilters(written, NO_FILTERS).toString()).toBe("range=7d");
  });

  it("have a key that changes with each of them", () => {
    const keys = new Set([
      filtersKey(NO_FILTERS),
      filtersKey({ ...NO_FILTERS, microphone: MICROPHONE }),
      filtersKey({ ...NO_FILTERS, detections: true }),
      filtersKey({ ...NO_FILTERS, ultrasound: true }),
      filtersKey({ ...NO_FILTERS, sort: "oldest" }),
    ]);
    expect(keys.size).toBe(5);
  });

  it("narrow the list by anything but the order", () => {
    expect(narrows(NO_FILTERS)).toBe(false);
    expect(narrows({ ...NO_FILTERS, sort: "oldest" })).toBe(false);
    expect(narrows({ ...NO_FILTERS, detections: true })).toBe(true);
    expect(narrows({ ...NO_FILTERS, ultrasound: true })).toBe(true);
    expect(narrows({ ...NO_FILTERS, microphone: MICROPHONE })).toBe(true);
  });
});
