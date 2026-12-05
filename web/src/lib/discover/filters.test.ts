import { describe, expect, it } from "vitest";
import {
  categoryOf,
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

describe("parseFilters", () => {
  it("reads no filter from an address without one", () => {
    expect(parse("range=7d")).toEqual(NO_FILTERS);
  });

  it("reads every filter", () => {
    expect(
      parse(
        `group=birds&species=turdus-merula&microphone=${MICROPHONE}&confidence=0.7&sort=confidence`,
      ),
    ).toEqual({
      group: "birds",
      species: "turdus-merula",
      microphone: MICROPHONE,
      confidence: 0.7,
      sort: "confidence",
    });
  });

  it("takes what it cannot read as no filter", () => {
    expect(
      parse("group=fish&species=Turdus%20merula&microphone=1&confidence=0.33&sort=name"),
    ).toEqual(NO_FILTERS);
  });
});

describe("withFilters", () => {
  it("writes only what differs from no filter and keeps the range", () => {
    const params = new URLSearchParams("range=7d");
    expect(withFilters(params, NO_FILTERS).toString()).toBe("range=7d");
    expect(withFilters(params, { ...NO_FILTERS, group: "bats", confidence: 0.9 }).toString()).toBe(
      "range=7d&group=bats&confidence=0.9",
    );
  });

  it("removes a filter that was set", () => {
    const params = new URLSearchParams("species=turdus-merula&sort=oldest&from=2026-12-01T00%3A00");
    expect(withFilters(params, NO_FILTERS).toString()).toBe("from=2026-12-01T00%3A00");
  });

  it("gives back what it was given", () => {
    const filters: Filters = {
      group: "birds",
      species: "bubo-bubo",
      microphone: MICROPHONE,
      confidence: 0.5,
      sort: "oldest",
    };
    expect(parseFilters(withFilters(new URLSearchParams(), filters))).toEqual(filters);
  });
});

describe("the filters as a whole", () => {
  it("have a key that changes with each of them", () => {
    const keys = new Set([
      filtersKey(NO_FILTERS),
      filtersKey({ ...NO_FILTERS, group: "birds" }),
      filtersKey({ ...NO_FILTERS, species: "bubo-bubo" }),
      filtersKey({ ...NO_FILTERS, microphone: MICROPHONE }),
      filtersKey({ ...NO_FILTERS, confidence: 0.5 }),
      filtersKey({ ...NO_FILTERS, sort: "oldest" }),
    ]);
    expect(keys.size).toBe(6);
  });

  it("narrow the list by anything but the order", () => {
    expect(narrows(NO_FILTERS)).toBe(false);
    expect(narrows({ ...NO_FILTERS, sort: "confidence" })).toBe(false);
    expect(narrows({ ...NO_FILTERS, group: "bats" })).toBe(true);
    expect(narrows({ ...NO_FILTERS, confidence: 0.5 })).toBe(true);
  });

  it("map a group to the species category of the contract", () => {
    expect(categoryOf("all")).toBeNull();
    expect(categoryOf("birds")).toBe("bird");
    expect(categoryOf("bats")).toBe("bat");
  });
});
