import { readFileSync } from "node:fs";
import { describe, expect, it, vi } from "vitest";
import type { Schemas } from "#lib/api/client.ts";
import { ANIMAL_CATEGORIES } from "#lib/labels.ts";
import {
  collectNewSpeciesPage,
  isNewInPeriod,
  NO_CHOICE,
  newSpeciesHref,
  ORDER_PARAM,
  ORDERS,
  oncePerSpecies,
  parseGrid,
  SEARCH_MAX,
  sortNewSpecies,
  withGrid,
} from "./grid.ts";

function speciesOf(
  id: string,
  firstEver: string | null,
  overrides: {
    common_name?: string;
    detection_count?: number;
    last_detected_at?: string | null;
  } = {},
): Schemas["Species"] {
  return {
    id,
    scientific_name: id,
    common_name: overrides.common_name ?? id,
    common_names: {},
    category: "bird",
    analyzers: ["birdnet"],
    description: null,
    descriptions: {},
    description_attribution: null,
    image_url: null,
    image_attribution: null,
    reference_url: null,
    conservation_status: null,
    watched: false,
    stats: {
      detection_count: overrides.detection_count ?? 1,
      first_detected_at: firstEver,
      last_detected_at: overrides.last_detected_at ?? firstEver,
      max_confidence: 0.9,
      first_ever_detected_at: firstEver,
    },
  };
}

describe("the species grid in the address", () => {
  it("reads the default from an address without a choice", () => {
    expect(parseGrid(new URLSearchParams("range=7d&group=birds"))).toEqual(NO_CHOICE);
  });

  it("reads the order, search and new-only filter", () => {
    expect(parseGrid(new URLSearchParams("order=name&q=%20Amsel%20&new=1"))).toEqual({
      order: "name",
      search: "Amsel",
      newOnly: true,
    });
    expect(parseGrid(new URLSearchParams("order=first&new=yes"))).toEqual({
      order: "first",
      search: "",
      newOnly: false,
    });
  });

  it("takes an unknown order as the default and cuts a long search", () => {
    const long = "a".repeat(SEARCH_MAX + 20);
    const choice = parseGrid(new URLSearchParams(`order=size&q=${long}`));
    expect(choice.order).toBe(NO_CHOICE.order);
    expect(choice.search).toHaveLength(SEARCH_MAX);
    expect(choice.newOnly).toBe(false);
  });

  it("writes only what differs from the default and keeps everything else", () => {
    const params = new URLSearchParams("range=7d&group=bats&order=name&q=x&new=1");
    expect(withGrid(params, NO_CHOICE).toString()).toBe("range=7d&group=bats");
    expect(withGrid(params, { order: "recent", search: " Eule ", newOnly: true }).toString()).toBe(
      "range=7d&group=bats&order=recent&q=Eule&new=1",
    );
  });

  it("gives back what it was given for every order and new-only toggle", () => {
    for (const order of ORDERS) {
      for (const newOnly of [false, true]) {
        const choice = { order, search: "Turdus", newOnly };
        expect(parseGrid(withGrid(new URLSearchParams(), choice))).toEqual(choice);
      }
    }
  });

  it("asks the API in an order it knows, including -first_detected_at", () => {
    expect(ORDER_PARAM).toEqual({
      count: "-detection_count",
      recent: "-last_detected_at",
      first: "-first_detected_at",
      name: "name",
    });
  });

  it("builds a link to new species keeping the active range and analyzer", () => {
    expect(newSpeciesHref(new URLSearchParams(""))).toBe("/discover/species?order=first&new=1");
    expect(newSpeciesHref(new URLSearchParams("range=season"))).toBe(
      "/discover/species?range=season&order=first&new=1",
    );
    expect(newSpeciesHref(new URLSearchParams("range=7d&analyzer=birdnet&ignored=1"))).toBe(
      "/discover/species?range=7d&analyzer=birdnet&order=first&new=1",
    );
    expect(newSpeciesHref(new URLSearchParams("from=2026-05-01T00:00&to=2026-05-08T00:00"))).toBe(
      "/discover/species?from=2026-05-01T00%3A00&to=2026-05-08T00%3A00&order=first&new=1",
    );
  });
});

describe("isNewInPeriod", () => {
  const window = {
    from: new Date("2026-05-06T00:00:00Z"),
    to: new Date("2026-05-07T00:00:00Z"),
  };

  it("checks half-open [from, to) membership of first_ever_detected_at", () => {
    expect(isNewInPeriod(speciesOf("a", "2026-05-06T00:00:00Z"), window)).toBe(true);
    expect(isNewInPeriod(speciesOf("b", "2026-05-06T23:59:59Z"), window)).toBe(true);
    expect(isNewInPeriod(speciesOf("c", "2026-05-05T23:59:59Z"), window)).toBe(false);
    expect(isNewInPeriod(speciesOf("d", "2026-05-07T00:00:00Z"), window)).toBe(false);
    expect(isNewInPeriod(speciesOf("e", null), window)).toBe(false);
    expect(isNewInPeriod({ stats: null }, window)).toBe(false);
  });
});

const OK_RESPONSE = new Response();

function okPage(
  items: Schemas["Species"][],
  next_cursor: string | null,
): {
  kind: "ok";
  data: { items: Schemas["Species"][]; next_cursor: string | null };
  response: Response;
} {
  return { kind: "ok", data: { items, next_cursor }, response: OK_RESPONSE };
}

describe("collectNewSpeciesPage", () => {
  const window = {
    from: new Date("2026-05-06T09:00:00Z"),
    to: new Date("2026-05-07T00:00:00Z"),
  };

  it("stops paging immediately at the first species older than the period", async () => {
    const fetchPage = vi.fn(async () =>
      okPage(
        [
          speciesOf("new-1", "2026-05-06T12:00:00Z"),
          speciesOf("new-2", "2026-05-06T09:30:00Z"),
          speciesOf("old-1", "2026-05-05T10:00:00Z"),
          speciesOf("old-2", "2026-05-01T10:00:00Z"),
        ],
        "cursor-page-2",
      ),
    );

    const result = await collectNewSpeciesPage(fetchPage, window, {
      signal: new AbortController().signal,
    });
    expect(fetchPage).toHaveBeenCalledTimes(1);
    expect(result).toEqual(
      okPage(
        [speciesOf("new-1", "2026-05-06T12:00:00Z"), speciesOf("new-2", "2026-05-06T09:30:00Z")],
        null,
      ),
    );
  });

  it("walks across page boundaries until the first non-new species and never fetches further pages", async () => {
    const pages: Record<string, { items: Schemas["Species"][]; next_cursor: string | null }> = {
      first: {
        items: [
          speciesOf("new-1", "2026-05-06T14:00:00Z"),
          speciesOf("new-2", "2026-05-06T12:00:00Z"),
        ],
        next_cursor: "p2",
      },
      p2: {
        items: [
          speciesOf("new-3", "2026-05-06T09:05:00Z"),
          speciesOf("old-1", "2026-05-06T08:59:59Z"),
        ],
        next_cursor: "p3",
      },
      p3: {
        items: [speciesOf("old-2", "2026-05-01T00:00:00Z")],
        next_cursor: null,
      },
    };
    const fetchPage = vi.fn(async (cursor?: string) => {
      const page = pages[cursor ?? "first"] ?? { items: [], next_cursor: null };
      return okPage(page.items, page.next_cursor);
    });

    const result = await collectNewSpeciesPage(fetchPage, window, {
      signal: new AbortController().signal,
    });
    expect(fetchPage).toHaveBeenCalledTimes(2);
    expect(fetchPage.mock.calls.map((args) => args[0])).toEqual([undefined, "p2"]);
    expect(result.kind).toBe("ok");
    if (result.kind === "ok") {
      expect(result.data.items.map((item) => item.id)).toEqual(["new-1", "new-2", "new-3"]);
      expect(result.data.next_cursor).toBeNull();
    }
  });

  it("skips species first detected after a past custom period and stops at those before it", async () => {
    const fetchPage = vi.fn(async () =>
      okPage(
        [
          speciesOf("after", "2026-05-08T10:00:00Z"),
          speciesOf("during", "2026-05-06T11:00:00Z"),
          speciesOf("before", "2026-05-06T08:00:00Z"),
        ],
        "p2",
      ),
    );

    const result = await collectNewSpeciesPage(fetchPage, window, {
      signal: new AbortController().signal,
    });
    expect(fetchPage).toHaveBeenCalledTimes(1);
    expect(result.kind).toBe("ok");
    if (result.kind === "ok") {
      expect(result.data.items.map((item) => item.id)).toEqual(["during"]);
      expect(result.data.next_cursor).toBeNull();
    }
  });

  // `species.season.json` holds one truncated first page of 6 recorded animal species
  // (not all 21 counted in `summary.season.json`), so this unit test verifies
  // pager-vs-`isNewInPeriod` consistency on recorded items; full grid-vs-summary
  // parity is exercised in `web/e2e/overview-news.spec.ts`.
  it("collects every recorded animal species matching isNewInPeriod across pages, including a window with none", async () => {
    const recordedSeason = JSON.parse(
      readFileSync(new URL("../../../e2e/recorded/species.season.json", import.meta.url), "utf8"),
    ) as Schemas["SpeciesPage"];
    const recordedClock = JSON.parse(
      readFileSync(new URL("../../../e2e/clock.json", import.meta.url), "utf8"),
    ) as { ranges: { season: { from: string; to: string }; today: { from: string; to: string } } };

    const animalSet = new Set<string>(ANIMAL_CATEGORIES);
    const recordedAnimals = recordedSeason.items
      .filter((item) => animalSet.has(item.category))
      .sort(
        (a, b) =>
          Date.parse(b.stats?.first_ever_detected_at ?? "") -
          Date.parse(a.stats?.first_ever_detected_at ?? ""),
      );

    // Split recorded animals across a boundary so some fall inside the window and some before it.
    const cutoffWindow = {
      from: new Date("2026-05-06T10:00:00Z"),
      to: new Date(recordedClock.ranges.season.to),
    };
    const expectedNewCount = recordedAnimals.filter((item) =>
      isNewInPeriod(item, cutoffWindow),
    ).length;
    expect(expectedNewCount).toBeGreaterThan(0);
    expect(expectedNewCount).toBeLessThan(recordedAnimals.length);

    const pagedResult = await collectNewSpeciesPage(
      async (cursor) => {
        const start = cursor ? Number(cursor) : 0;
        const chunk = recordedAnimals.slice(start, start + 2);
        const next = start + 2 < recordedAnimals.length ? String(start + 2) : null;
        return okPage(chunk, next);
      },
      cutoffWindow,
      { signal: new AbortController().signal },
    );
    expect(pagedResult.kind).toBe("ok");
    if (pagedResult.kind === "ok") {
      expect(pagedResult.data.items).toHaveLength(expectedNewCount);
      expect(pagedResult.data.next_cursor).toBeNull();
    }

    // Window with none of the recorded season animal species first detected in it.
    const emptyWindow = {
      from: new Date(recordedClock.ranges.today.from),
      to: new Date(recordedClock.ranges.today.to),
    };
    const expectedEmptyCount = recordedAnimals.filter((item) =>
      isNewInPeriod(item, emptyWindow),
    ).length;
    expect(expectedEmptyCount).toBe(0);

    const fetchEmpty = vi.fn(async () => okPage(recordedAnimals.slice(0, 2), "2"));
    const emptyResult = await collectNewSpeciesPage(fetchEmpty, emptyWindow, {
      signal: new AbortController().signal,
    });
    expect(fetchEmpty).toHaveBeenCalledTimes(1);
    expect(emptyResult).toEqual(okPage([], null));
  });
});

describe("sortNewSpecies", () => {
  const items = [
    speciesOf("b", "2026-05-06T12:00:00Z", {
      common_name: "Zebra Finch",
      detection_count: 2,
      last_detected_at: "2026-05-06T12:00:00Z",
    }),
    speciesOf("a", "2026-05-06T10:00:00Z", {
      common_name: "Blackbird",
      detection_count: 9,
      last_detected_at: "2026-05-06T15:00:00Z",
    }),
  ];

  it("keeps API order for first and reorders for count, recent and name", () => {
    expect(sortNewSpecies(items, "first", "en").map((item) => item.id)).toEqual(["b", "a"]);
    expect(sortNewSpecies(items, "count", "en").map((item) => item.id)).toEqual(["a", "b"]);
    expect(sortNewSpecies(items, "recent", "en").map((item) => item.id)).toEqual(["a", "b"]);
    expect(sortNewSpecies(items, "name", "en").map((item) => item.id)).toEqual(["a", "b"]);
  });
});

describe("oncePerSpecies", () => {
  it("keeps the first card of a species that a later page brings again", () => {
    const pages = [
      { id: "a", n: 9 },
      { id: "b", n: 5 },
      { id: "b", n: 4 },
      { id: "c", n: 3 },
    ];
    expect(oncePerSpecies(pages)).toEqual([
      { id: "a", n: 9 },
      { id: "b", n: 5 },
      { id: "c", n: 3 },
    ]);
    expect(oncePerSpecies([])).toEqual([]);
  });
});
