import { describe, expect, it } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import { ANIMAL_CATEGORIES } from "#lib/labels.ts";
import {
  analyzerOf,
  analyzerParam,
  animalCategories,
  availableAnalyzers,
  CONFIDENCE_MAX,
  CONFIDENCE_STEP,
  categoryOf,
  categoryValidation,
  confidenceFloor,
  confidenceStart,
  type Filters,
  filtersKey,
  groupOf,
  groupSwitchEntries,
  isSoundClassCategory,
  isUnvalidated,
  NO_FILTERS,
  narrows,
  parseFilters,
  reviewStateParam,
  roundConfidence,
  soundClassRedirectGroup,
  speciesCategories,
  tabSearch,
  withAnalyzer,
  withFilters,
  withGroup,
} from "./filters.ts";

const MICROPHONE = "01a24748-6e56-724d-ba76-b61faa8110ca";

const FIVE_CATEGORIES: Schemas["CategoryStats"][] = [
  {
    category: "bird",
    record_type: "species",
    detection_count: 120,
    species_count: 14,
    validation: "benchmarked",
  },
  {
    category: "amphibian",
    record_type: "species",
    detection_count: 8,
    species_count: 2,
    validation: "unvalidated",
  },
  {
    category: "insect",
    record_type: "species",
    detection_count: 5,
    species_count: 1,
    validation: "validated",
  },
  {
    category: "human",
    record_type: "sound_class",
    detection_count: 4,
    species_count: 1,
    validation: "unvalidated",
  },
  {
    category: "environment",
    record_type: "sound_class",
    detection_count: 9,
    species_count: 2,
    validation: "unvalidated",
  },
];

function parse(search: string): Filters {
  return parseFilters(new URLSearchParams(search));
}

describe("parseFilters", () => {
  it("reads no filter from an address without one", () => {
    expect(parse("range=7d")).toEqual(NO_FILTERS);
  });

  it("reads every filter with canonical contract category names", () => {
    expect(
      parse(
        `group=amphibian&analyzer=bats&species=hyla-arborea&microphone=${MICROPHONE}&confidence=0.7&review=confirmed&sort=confidence`,
      ),
    ).toEqual({
      group: "amphibian",
      analyzer: "bats",
      species: "hyla-arborea",
      microphone: MICROPHONE,
      confidence: 0.7,
      review: "confirmed",
      sort: "confidence",
    });
  });

  it("keeps the earlier plural group values birds and bats working", () => {
    expect(parse("group=birds").group).toBe("bird");
    expect(parse("group=bats").group).toBe("bat");
  });

  it("takes what it cannot read as no filter", () => {
    expect(
      parse(
        "group=dragon&species=Turdus%20merula&microphone=1&confidence=0.33&review=maybe&sort=name",
      ),
    ).toEqual(NO_FILTERS);
  });
});

describe("withFilters", () => {
  it("writes only what differs from no filter and keeps the range", () => {
    const params = new URLSearchParams("range=7d");
    expect(withFilters(params, NO_FILTERS).toString()).toBe("range=7d");
    expect(withFilters(params, { ...NO_FILTERS, group: "bat", confidence: 0.9 }).toString()).toBe(
      "range=7d&group=bat&confidence=0.9",
    );
  });

  it("removes a filter that was set", () => {
    const params = new URLSearchParams("species=turdus-merula&sort=oldest&from=2026-12-01T00%3A00");
    expect(withFilters(params, NO_FILTERS).toString()).toBe("from=2026-12-01T00%3A00");
  });

  it("gives back what it was given", () => {
    const filters: Filters = {
      group: "amphibian",
      analyzer: "bats",
      species: "hyla-arborea",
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
      filtersKey({ ...NO_FILTERS, group: "bird" }),
      filtersKey({ ...NO_FILTERS, analyzer: "bats" }),
      filtersKey({ ...NO_FILTERS, species: "bubo-bubo" }),
      filtersKey({ ...NO_FILTERS, microphone: MICROPHONE }),
      filtersKey({ ...NO_FILTERS, confidence: 0.5 }),
      filtersKey({ ...NO_FILTERS, review: "all" }),
      filtersKey({ ...NO_FILTERS, review: "rejected" }),
      filtersKey({ ...NO_FILTERS, sort: "oldest" }),
    ]);
    expect(keys.size).toBe(9);
  });

  it("narrow the list by anything but the order and showing all review states", () => {
    expect(narrows(NO_FILTERS)).toBe(false);
    expect(narrows({ ...NO_FILTERS, sort: "confidence" })).toBe(false);
    expect(narrows({ ...NO_FILTERS, review: "all" })).toBe(false);
    expect(narrows({ ...NO_FILTERS, review: "rejected" })).toBe(true);
    expect(narrows({ ...NO_FILTERS, review: "confirmed" })).toBe(true);
    expect(narrows({ ...NO_FILTERS, review: "unreviewed" })).toBe(true);
    expect(narrows({ ...NO_FILTERS, group: "bat" })).toBe(true);
    expect(narrows({ ...NO_FILTERS, analyzer: "bats" })).toBe(true);
    expect(narrows({ ...NO_FILTERS, confidence: 0.5 })).toBe(true);
  });

  it("maps review filters to the API review_state query parameter", () => {
    expect(reviewStateParam("active")).toEqual(["unreviewed", "confirmed"]);
    expect(reviewStateParam("all")).toBeUndefined();
    expect(reviewStateParam("unreviewed")).toEqual(["unreviewed"]);
    expect(reviewStateParam("confirmed")).toEqual(["confirmed"]);
    expect(reviewStateParam("rejected")).toEqual(["rejected"]);
  });

  it("maps a group to the species category of the contract", () => {
    expect(categoryOf("all")).toBeNull();
    expect(categoryOf("bird")).toBe("bird");
    expect(categoryOf("amphibian")).toBe("amphibian");
    expect(categoryOf("human")).toBe("human");
    expect(categoryOf("environment")).toBe("environment");
  });
});

describe("the group switch from /stats/categories (R1)", () => {
  it("orders all, then species categories in answer order, then sound classes apart", () => {
    const built = groupSwitchEntries(FIVE_CATEGORIES, "all");
    expect(built.species.map((entry) => entry.group)).toEqual([
      "all",
      "bird",
      "amphibian",
      "insect",
    ]);
    expect(built.soundClasses.map((entry) => entry.group)).toEqual(["human", "environment"]);
    expect(built.species.map((entry) => [entry.group, entry.unvalidated])).toEqual([
      ["all", false],
      ["bird", false],
      ["amphibian", true],
      ["insect", false],
    ]);
    expect(built.soundClasses.map((entry) => [entry.group, entry.unvalidated])).toEqual([
      ["human", true],
      ["environment", true],
    ]);
  });

  it("keeps sound classes apart even if the answer interleaves them", () => {
    const interleaved = [
      FIVE_CATEGORIES[4] as Schemas["CategoryStats"],
      FIVE_CATEGORIES[1] as Schemas["CategoryStats"],
      FIVE_CATEGORIES[3] as Schemas["CategoryStats"],
      FIVE_CATEGORIES[0] as Schemas["CategoryStats"],
    ];
    const built = groupSwitchEntries(interleaved, "all");
    expect(built.species.map((entry) => entry.group)).toEqual(["all", "amphibian", "bird"]);
    expect(built.soundClasses.map((entry) => entry.group)).toEqual(["environment", "human"]);
  });

  it("omits unheard categories unless the address names one", () => {
    const withoutBats = groupSwitchEntries(FIVE_CATEGORIES, "all");
    expect(withoutBats.species.some((entry) => entry.group === "bat")).toBe(false);

    const addressBats = groupSwitchEntries(FIVE_CATEGORIES, "bat");
    expect(addressBats.species.at(-1)).toEqual({
      group: "bat",
      kind: "species",
      validation: null,
      unvalidated: false,
      absent: true,
    });

    const addressOther = groupSwitchEntries(FIVE_CATEGORIES, "other");
    expect(addressOther.soundClasses.at(-1)).toEqual({
      group: "other",
      kind: "sound_class",
      validation: null,
      unvalidated: false,
      absent: true,
    });
  });

  it("treats any validation other than benchmarked or validated as unvalidated", () => {
    expect(isUnvalidated("benchmarked")).toBe(false);
    expect(isUnvalidated("validated")).toBe(false);
    expect(isUnvalidated("unvalidated")).toBe(true);
    expect(isUnvalidated("experimental")).toBe(true);
    expect(isUnvalidated(null)).toBe(false);
    expect(categoryValidation(FIVE_CATEGORIES, "bird")).toBe("benchmarked");
    expect(categoryValidation(FIVE_CATEGORIES, "amphibian")).toBe("unvalidated");
    expect(categoryValidation(FIVE_CATEGORIES, "bat")).toBeNull();
  });

  it("offers only entries that survive groupOf(withGroup(...))", () => {
    const withUnknown: Schemas["CategoryStats"][] = [
      ...FIVE_CATEGORIES,
      {
        category: "mollusk" as Schemas["SpeciesCategory"],
        record_type: "species",
        detection_count: 2,
        species_count: 1,
        validation: "unvalidated",
      },
    ];
    const built = groupSwitchEntries(withUnknown, "all");
    for (const entry of [...built.species, ...built.soundClasses]) {
      expect(groupOf(withGroup(new URLSearchParams(), entry.group))).toBe(entry.group);
    }
  });

  it("offers every contract category as fallback when /stats/categories failed, without validation marks", () => {
    const emptyOk = groupSwitchEntries([], "all");
    expect(emptyOk.species.map((entry) => entry.group)).toEqual(["all"]);
    expect(emptyOk.soundClasses).toEqual([]);

    const fallback = groupSwitchEntries([], "all", { fallback: true });
    expect(fallback.species.map((entry) => entry.group)).toEqual(["all", ...ANIMAL_CATEGORIES]);
    expect(fallback.soundClasses.map((entry) => entry.group)).toEqual([
      "human",
      "environment",
      "other",
    ]);
    for (const entry of [...fallback.species, ...fallback.soundClasses]) {
      expect(entry.unvalidated).toBe(false);
      expect(groupOf(withGroup(new URLSearchParams(), entry.group))).toBe(entry.group);
    }
  });
});

describe("the group across the tabs (R2 & R3)", () => {
  it("asks for animal species at all, and for the single category otherwise", () => {
    expect(speciesCategories("bird", FIVE_CATEGORIES)).toEqual(["bird"]);
    expect(speciesCategories("amphibian", FIVE_CATEGORIES)).toEqual(["amphibian"]);
    expect(speciesCategories("human", FIVE_CATEGORIES)).toEqual(["human"]);
    expect(speciesCategories("environment", FIVE_CATEGORIES)).toEqual(["environment"]);
    const all = speciesCategories("all", FIVE_CATEGORIES);
    expect(all).toEqual([...ANIMAL_CATEGORIES]);
    expect(all).not.toContain("human");
    expect(all).not.toContain("environment");
    expect(all).not.toContain("other");
  });

  it("respects record_type from /stats/categories when deriving animal categories", () => {
    const custom: Schemas["CategoryStats"][] = [
      ...FIVE_CATEGORIES,
      {
        category: "mammal",
        record_type: "sound_class",
        detection_count: 3,
        species_count: 1,
        validation: "unvalidated",
      },
      {
        category: "mollusk" as Schemas["SpeciesCategory"],
        record_type: "species",
        detection_count: 2,
        species_count: 1,
        validation: "unvalidated",
      },
    ];
    const animals = animalCategories(custom);
    expect(animals).toContain("mollusk");
    expect(animals).not.toContain("mammal");
    expect(animals).not.toContain("human");
    expect(isSoundClassCategory("mammal", custom)).toBe(true);
    expect(isSoundClassCategory("human", FIVE_CATEGORIES)).toBe(true);
    expect(isSoundClassCategory("bird", FIVE_CATEGORIES)).toBe(false);
  });

  it("redirects legacy species links at group=all to their sound-class group", () => {
    expect(soundClassRedirectGroup("all", "environment", FIVE_CATEGORIES)).toBe("environment");
    expect(soundClassRedirectGroup("all", "human", FIVE_CATEGORIES)).toBe("human");
    expect(soundClassRedirectGroup("all", "other", FIVE_CATEGORIES)).toBe("other");
    expect(soundClassRedirectGroup("all", "bird", FIVE_CATEGORIES)).toBeNull();
    expect(soundClassRedirectGroup("environment", "environment", FIVE_CATEGORIES)).toBeNull();
    expect(soundClassRedirectGroup("all", "mollusk", FIVE_CATEGORIES)).toBeNull();
    expect(soundClassRedirectGroup("all", null, FIVE_CATEGORIES)).toBeNull();
  });

  it("reads contract categories and legacy birds/bats, anything unknown as all", () => {
    expect(groupOf(new URLSearchParams("group=amphibian"))).toBe("amphibian");
    expect(groupOf(new URLSearchParams("group=fish"))).toBe("fish");
    expect(groupOf(new URLSearchParams("group=human"))).toBe("human");
    expect(groupOf(new URLSearchParams("group=birds"))).toBe("bird");
    expect(groupOf(new URLSearchParams("group=bats"))).toBe("bat");
    expect(groupOf(new URLSearchParams("group=dragon"))).toBe("all");
    expect(groupOf(new URLSearchParams("group=toString"))).toBe("all");
  });

  it("changes the group, keeps the rest and drops the species", () => {
    const params = new URLSearchParams("range=7d&species=bubo-bubo&order=name&q=eule");
    expect(withGroup(params, "bird").toString()).toBe("range=7d&order=name&q=eule&group=bird");
    expect(withGroup(new URLSearchParams("group=bat"), "all").toString()).toBe("");
  });

  it("carries the range and normalized group to another tab, nothing of this one", () => {
    expect(tabSearch(new URLSearchParams("range=7d&group=bats&sort=oldest&q=x"))).toBe(
      "?range=7d&group=bat",
    );
    expect(tabSearch(new URLSearchParams("range=7d&group=amphibian&sort=oldest"))).toBe(
      "?range=7d&group=amphibian",
    );
    expect(tabSearch(new URLSearchParams("species=bubo-bubo"))).toBe("");
    expect(tabSearch(new URLSearchParams("range=7d&group=bird&analyzer=bats&sort=oldest"))).toBe(
      "?range=7d&group=bird&analyzer=bats",
    );
  });
});

describe("the analyzer filter", () => {
  it("reads a valid analyzer slug from the address and treats all or invalid values as null", () => {
    expect(analyzerOf(new URLSearchParams(""))).toBeNull();
    expect(analyzerOf(new URLSearchParams("analyzer=all"))).toBeNull();
    expect(analyzerOf(new URLSearchParams("analyzer="))).toBeNull();
    expect(analyzerOf(new URLSearchParams("analyzer=Bad%20Value"))).toBeNull();
    expect(analyzerOf(new URLSearchParams("analyzer=birdnet"))).toBe("birdnet");
    expect(analyzerOf(new URLSearchParams("analyzer=bats"))).toBe("bats");
  });

  it("writes or removes analyzer while preserving range and group", () => {
    const base = new URLSearchParams("range=season&group=bird");
    expect(withAnalyzer(base, "bats").toString()).toBe("range=season&group=bird&analyzer=bats");
    expect(withAnalyzer(new URLSearchParams("range=season&analyzer=bats"), null).toString()).toBe(
      "range=season",
    );
  });

  it("maps the chosen analyzer to the API query list or undefined for all", () => {
    expect(analyzerParam(null)).toBeUndefined();
    expect(analyzerParam("bats")).toEqual(["bats"]);
    expect(analyzerParam("birdnet")).toEqual(["birdnet"]);
  });

  it("lists available analysis modules from /modules and falls back to /info capabilities", () => {
    const modules: Schemas["Module"][] = [
      {
        id: "birdnet",
        category: "analysis",
        available: true,
        enabled: true,
        state: "running",
        updated_at: "2026-12-05T08:00:00Z",
      },
      {
        id: "bats",
        category: "analysis",
        available: true,
        enabled: false,
        state: "disabled",
        updated_at: "2026-12-05T08:00:00Z",
      },
      {
        id: "cloud_sync",
        category: "sync",
        available: true,
        enabled: true,
        state: "idle",
        updated_at: "2026-12-05T08:00:00Z",
      },
      {
        id: "other_net" as Schemas["ModuleId"],
        category: "analysis",
        available: false,
        enabled: false,
        state: "unavailable",
        updated_at: "2026-12-05T08:00:00Z",
      },
    ];
    expect(availableAnalyzers(modules, ["birdnet"])).toEqual(["birdnet", "bats"]);
    expect(availableAnalyzers(null, ["birdnet", "bats", "cloud_sync", "weather"])).toEqual([
      "birdnet",
      "bats",
    ]);
    expect(availableAnalyzers(null, ["birdnet", "cloud_sync"])).toEqual(["birdnet"]);
    expect(availableAnalyzers(null, null)).toEqual([]);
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

  it("starts at the analyzers' least confidence of the group and chosen analyzer (D5)", () => {
    const settings = { birdnet: { min_confidence: 0.65 }, bats: { min_confidence: 0.5 } };
    const station = settings as Parameters<typeof confidenceFloor>[0];
    expect(confidenceFloor(station, "bird")).toBe(0.65);
    // Both BirdNET+ V3.0 and the bat worker report `bat`, so `bat` takes the lower of the two.
    expect(confidenceFloor(station, "bat")).toBe(0.5);
    expect(confidenceFloor(station, "bat", "birdnet")).toBe(0.65);
    expect(confidenceFloor(station, "bat", "bats")).toBe(0.5);
    expect(confidenceFloor(station, "all", "birdnet")).toBe(0.65);
    expect(confidenceFloor(station, "all", "bats")).toBe(0.5);
    // When BirdNET's floor is lower than the bat worker's, a BirdNET bat must not be hidden
    // behind the bat worker's higher threshold.
    const lowBirdnet = {
      birdnet: { min_confidence: 0.25 },
      bats: { min_confidence: 0.5 },
    } as Parameters<typeof confidenceFloor>[0];
    expect(confidenceFloor(lowBirdnet, "bat")).toBe(0.25);
    expect(confidenceFloor(lowBirdnet, "bat", "birdnet")).toBe(0.25);
    expect(confidenceFloor(lowBirdnet, "bat", "bats")).toBe(0.5);
    // All groups and other categories: the lower one, so nothing stored is out of reach.
    expect(confidenceFloor(station, "all")).toBe(0.5);
    expect(confidenceFloor(station, "amphibian")).toBe(0.5);
    const odd = { birdnet: { min_confidence: 0.62 } } as Parameters<typeof confidenceFloor>[0];
    expect(confidenceFloor(odd, "bird")).toBe(0.6);
  });

  it("starts at 0 without settings or without the chosen analyzer", () => {
    expect(confidenceFloor(null, "all")).toBe(0);
    const birds = { birdnet: { min_confidence: 0.65 } } as Parameters<typeof confidenceFloor>[0];
    // BirdNET-only station still detects bats, so `bat` uses BirdNET's floor unless `bats` is chosen.
    expect(confidenceFloor(birds, "bat")).toBe(0.65);
    expect(confidenceFloor(birds, "bat", "birdnet")).toBe(0.65);
    expect(confidenceFloor(birds, "bat", "bats")).toBe(0);
    expect(confidenceFloor(birds, "all")).toBe(0.65);
  });

  it("rounds a floor near 0 down to 0 and one above the highest step to it", () => {
    const low = { birdnet: { min_confidence: 0.03 } } as Parameters<typeof confidenceFloor>[0];
    expect(confidenceFloor(low, "bird")).toBe(0);
    const high = { birdnet: { min_confidence: 0.99 } } as Parameters<typeof confidenceFloor>[0];
    expect(confidenceFloor(high, "bird")).toBe(CONFIDENCE_MAX);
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
