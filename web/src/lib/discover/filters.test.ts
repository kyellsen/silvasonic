import { describe, expect, it } from "vitest";
import { ANIMAL_CATEGORIES } from "#lib/labels.ts";
import {
  CONFIDENCE_MAX,
  CONFIDENCE_STEP,
  categoryOf,
  confidenceFloor,
  confidenceStart,
  type Filters,
  filtersKey,
  groupOf,
  NO_FILTERS,
  narrows,
  parseFilters,
  reviewStateParam,
  roundConfidence,
  speciesCategories,
  tabSearch,
  withFilters,
  withGroup,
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
        `group=birds&species=turdus-merula&microphone=${MICROPHONE}&confidence=0.7&review=confirmed&sort=confidence`,
      ),
    ).toEqual({
      group: "birds",
      species: "turdus-merula",
      microphone: MICROPHONE,
      confidence: 0.7,
      review: "confirmed",
      sort: "confidence",
    });
  });

  it("takes what it cannot read as no filter", () => {
    expect(
      parse(
        "group=fish&species=Turdus%20merula&microphone=1&confidence=0.33&review=maybe&sort=name",
      ),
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
      review: "rejected",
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
      filtersKey({ ...NO_FILTERS, review: "all" }),
      filtersKey({ ...NO_FILTERS, review: "rejected" }),
      filtersKey({ ...NO_FILTERS, sort: "oldest" }),
    ]);
    expect(keys.size).toBe(8);
  });

  it("narrow the list by anything but the order and showing all review states", () => {
    expect(narrows(NO_FILTERS)).toBe(false);
    expect(narrows({ ...NO_FILTERS, sort: "confidence" })).toBe(false);
    expect(narrows({ ...NO_FILTERS, review: "all" })).toBe(false);
    expect(narrows({ ...NO_FILTERS, review: "rejected" })).toBe(true);
    expect(narrows({ ...NO_FILTERS, review: "confirmed" })).toBe(true);
    expect(narrows({ ...NO_FILTERS, review: "unreviewed" })).toBe(true);
    expect(narrows({ ...NO_FILTERS, group: "bats" })).toBe(true);
    expect(narrows({ ...NO_FILTERS, confidence: 0.5 })).toBe(true);
  });

  it("maps review filters to the API review_state query parameter", () => {
    expect(reviewStateParam("active")).toEqual(["unreviewed", "confirmed"]);
    expect(reviewStateParam("all")).toBeUndefined();
    expect(reviewStateParam("unreviewed")).toEqual(["unreviewed"]);
    expect(reviewStateParam("confirmed")).toEqual(["confirmed"]);
    expect(reviewStateParam("rejected")).toEqual(["rejected"]);
  });

  it("map a group to the species category of the contract", () => {
    expect(categoryOf("all")).toBeNull();
    expect(categoryOf("birds")).toBe("bird");
    expect(categoryOf("bats")).toBe("bat");
  });
});

describe("the group across the tabs", () => {
  it("asks for the species of a group, and for all of them the animal species", () => {
    expect(speciesCategories("birds")).toEqual(["bird"]);
    expect(speciesCategories("bats")).toEqual(["bat"]);
    expect(speciesCategories("all")).toEqual([...ANIMAL_CATEGORIES]);
    expect(speciesCategories("all")).not.toContain("environment");
  });

  it("reads the group, anything else as all", () => {
    expect(groupOf(new URLSearchParams("group=bats"))).toBe("bats");
    expect(groupOf(new URLSearchParams("group=fish"))).toBe("all");
  });

  it("changes the group, keeps the rest and drops the species", () => {
    const params = new URLSearchParams("range=7d&species=bubo-bubo&order=name&q=eule");
    expect(withGroup(params, "birds").toString()).toBe("range=7d&order=name&q=eule&group=birds");
    expect(withGroup(new URLSearchParams("group=bats"), "all").toString()).toBe("");
  });

  it("carries the range and the group to another tab, nothing of this one", () => {
    expect(tabSearch(new URLSearchParams("range=7d&group=bats&sort=oldest&q=x"))).toBe(
      "?range=7d&group=bats",
    );
    expect(tabSearch(new URLSearchParams("species=bubo-bubo"))).toBe("");
  });
});

describe("the least confidence", () => {
  it("rounds to steps of 5 % between 0 and the highest on offer", () => {
    expect(roundConfidence(0.83)).toBe(0.85);
    expect(roundConfidence(0.82)).toBe(0.8);
    expect(roundConfidence(0.7000000001)).toBe(0.7);
    expect(roundConfidence(-0.2)).toBe(0);
    expect(roundConfidence(1)).toBe(CONFIDENCE_MAX);
  });

  it("reads a step from the address, the former steps 0.5, 0.7 and 0.9 included", () => {
    for (const value of ["0.5", "0.7", "0.9", "0.65", "0.85", "0.95"]) {
      expect(parse(`confidence=${value}`).confidence).toBe(Number(value));
    }
  });

  it("reads no filter from a value off the steps, out of range or unreadable", () => {
    for (const value of ["0.33", "0", "-0.5", "1", "1.5", "", "abc", "NaN", "Infinity"]) {
      expect(parse(`confidence=${value}`).confidence).toBeNull();
    }
  });

  it("writes the step as a fraction and drops it for all detections", () => {
    const params = new URLSearchParams("range=7d");
    expect(withFilters(params, { ...NO_FILTERS, confidence: 0.85 }).toString()).toBe(
      "range=7d&confidence=0.85",
    );
    expect(withFilters(params, { ...NO_FILTERS, confidence: null }).toString()).toBe("range=7d");
  });

  it("starts at the analyzers' least confidence of the group, rounded down to a step", () => {
    const settings = { birdnet: { min_confidence: 0.65 }, bats: { min_confidence: 0.5 } };
    const station = settings as Parameters<typeof confidenceFloor>[0];
    expect(confidenceFloor(station, "birds")).toBe(0.65);
    expect(confidenceFloor(station, "bats")).toBe(0.5);
    // All groups: the lower one, so nothing stored is out of reach.
    expect(confidenceFloor(station, "all")).toBe(0.5);
    const odd = { birdnet: { min_confidence: 0.62 } } as Parameters<typeof confidenceFloor>[0];
    expect(confidenceFloor(odd, "birds")).toBe(0.6);
  });

  it("starts at 0 without settings or without the group's analyzer", () => {
    expect(confidenceFloor(null, "all")).toBe(0);
    const birds = { birdnet: { min_confidence: 0.65 } } as Parameters<typeof confidenceFloor>[0];
    expect(confidenceFloor(birds, "bats")).toBe(0);
    expect(confidenceFloor(birds, "all")).toBe(0.65);
  });

  it("rounds a floor near 0 down to 0 and one above the highest step to it", () => {
    const low = { birdnet: { min_confidence: 0.03 } } as Parameters<typeof confidenceFloor>[0];
    expect(confidenceFloor(low, "birds")).toBe(0);
    const high = { birdnet: { min_confidence: 0.99 } } as Parameters<typeof confidenceFloor>[0];
    expect(confidenceFloor(high, "birds")).toBe(CONFIDENCE_MAX);
  });

  it("starts at the floor, or one step below a chosen value at or under it", () => {
    expect(confidenceStart(0.65, null)).toBe(0.65);
    expect(confidenceStart(0.65, 0.8)).toBe(0.65);
    // A link from before the threshold was raised keeps its value.
    expect(confidenceStart(0.65, 0.5)).toBe(0.45);
    expect(confidenceStart(0.65, 0.65)).toBe(0.6);
    expect(confidenceStart(0, 0.05)).toBe(0);
  });

  it("reads a value with a trailing zero", () => {
    expect(parse("confidence=0.50").confidence).toBe(0.5);
  });

  it("writes and reads every step unchanged", () => {
    const steps = Math.round(CONFIDENCE_MAX / CONFIDENCE_STEP);
    for (let step = 1; step <= steps; step += 1) {
      const value = roundConfidence(step * CONFIDENCE_STEP);
      const search = withFilters(new URLSearchParams(), { ...NO_FILTERS, confidence: value });
      expect(search.get("confidence")).toMatch(/^0\.\d{1,2}$/);
      expect(parse(search.toString()).confidence).toBe(value);
    }
  });
});
