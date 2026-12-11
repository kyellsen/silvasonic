import { describe, expect, it } from "vitest";
import { ANIMAL_CATEGORIES } from "#lib/labels.ts";
import {
  discoverListFilter,
  exportHref,
  exportQuery,
  exportQueryFor,
  recordingListFilter,
  speciesListFilter,
} from "./export.ts";
import { type Filters, NO_FILTERS } from "./filters.ts";

const MICROPHONE = "01a24748-6e56-724d-ba76-b61faa8110ca";
const WINDOW = {
  from: new Date("2026-12-01T00:00:00Z"),
  to: new Date("2026-12-08T00:00:00Z"),
};

function paramsOf(href: string): URLSearchParams {
  const [path, search] = href.split("?");
  expect(path).toBe("/api/v1/detections/export");
  return new URLSearchParams(search);
}

describe("exportQuery", () => {
  it("asks for animal species and hides rejected detections by default, matching the list", () => {
    expect(exportQuery("csv", NO_FILTERS, WINDOW, "en")).toEqual({
      format: "csv",
      lang: "en",
      from: "2026-12-01T00:00:00.000Z",
      to: "2026-12-08T00:00:00.000Z",
      category: [...ANIMAL_CATEGORIES],
      species_id: undefined,
      microphone_id: undefined,
      min_confidence: undefined,
      review_state: ["unreviewed", "confirmed"],
    });
  });

  it("carries every filter the list reads with, for one animal group or a sound class", () => {
    const filters: Filters = {
      group: "bat",
      species: "myotis-daubentonii",
      microphone: MICROPHONE,
      confidence: 0.7,
      review: "all",
      sort: "confidence",
    };
    expect(exportQuery("ndjson", filters, WINDOW, "en")).toEqual({
      format: "ndjson",
      lang: "en",
      from: "2026-12-01T00:00:00.000Z",
      to: "2026-12-08T00:00:00.000Z",
      category: ["bat"],
      species_id: ["myotis-daubentonii"],
      microphone_id: [MICROPHONE],
      min_confidence: 0.7,
      review_state: undefined,
    });
    expect(
      exportQuery("csv", { ...NO_FILTERS, group: "environment" }, WINDOW, "en").category,
    ).toEqual(["environment"]);
  });

  it("names the app's language, which a link cannot send as a header", () => {
    expect(exportQuery("csv", NO_FILTERS, WINDOW, "de").lang).toBe("de");
    const params = paramsOf(exportHref(exportQuery("csv", NO_FILTERS, WINDOW, "de")));
    expect(params.get("lang")).toBe("de");
  });

  it("does not depend on the order of the list", () => {
    const newest = exportQuery("csv", NO_FILTERS, WINDOW, "en");
    expect(exportQuery("csv", { ...NO_FILTERS, sort: "oldest" }, WINDOW, "en")).toEqual(newest);
  });
});

describe("exportHref", () => {
  it("is an address of the export on the page's own origin", () => {
    const params = paramsOf(exportHref(exportQuery("csv", NO_FILTERS, WINDOW, "en")));
    expect(Object.fromEntries(params)).toEqual({
      format: "csv",
      lang: "en",
      from: "2026-12-01T00:00:00.000Z",
      to: "2026-12-08T00:00:00.000Z",
      category: ANIMAL_CATEGORIES.join(","),
      review_state: "unreviewed,confirmed",
    });
  });

  it("writes a list as one parameter with commas and leaves out what is unset", () => {
    const href = exportHref({
      format: "csv",
      species_id: ["turdus-merula", "erithacus-rubecula"],
      min_confidence: 0.5,
      category: undefined,
    });
    const params = paramsOf(href);
    expect(params.get("species_id")).toBe("turdus-merula,erithacus-rubecula");
    expect(params.get("min_confidence")).toBe("0.5");
    expect(params.has("category")).toBe(false);
  });

  it("encodes the time range for the address", () => {
    const href = exportHref(exportQuery("csv", NO_FILTERS, WINDOW, "en"));
    expect(href).toContain("from=2026-12-01T00%3A00%3A00.000Z");
  });
});

function stripKeys<T extends Record<string, unknown>>(
  obj: T,
  keys: readonly string[],
): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(obj)) {
    if (!keys.includes(k) && v !== undefined) out[k] = v;
  }
  return out;
}

describe("page-scoped export queries", () => {
  it("matches the species page detections list query apart from paging and sort", () => {
    const filter = speciesListFilter("turdus-merula", WINDOW);
    const listQuery = { ...filter, sort: "-started_at" as const, limit: 50, cursor: undefined };
    const query = exportQueryFor("csv", filter, "en");

    expect(stripKeys(query, ["format", "lang"])).toEqual(
      stripKeys(listQuery, ["sort", "limit", "cursor"]),
    );
    expect(Object.fromEntries(paramsOf(exportHref(query)))).toEqual({
      format: "csv",
      lang: "en",
      from: "2026-12-01T00:00:00.000Z",
      to: "2026-12-08T00:00:00.000Z",
      species_id: "turdus-merula",
    });
  });

  it("matches the recording page detections list query apart from paging and sort", () => {
    const recordingId = "01a24749-990a-7177-9f28-40a4b03d1dd4";
    const filter = recordingListFilter(recordingId);
    const listQuery = { ...filter, sort: "started_at" as const, limit: 100, cursor: undefined };
    const query = exportQueryFor("ndjson", filter, "de");

    expect(stripKeys(query, ["format", "lang"])).toEqual(
      stripKeys(listQuery, ["sort", "limit", "cursor"]),
    );
    expect(Object.fromEntries(paramsOf(exportHref(query)))).toEqual({
      format: "ndjson",
      lang: "de",
      recording_id: recordingId,
    });
  });

  it("reuses discoverListFilter inside exportQuery", () => {
    const filter = discoverListFilter(NO_FILTERS, WINDOW);
    expect(exportQueryFor("csv", filter, "en")).toEqual(
      exportQuery("csv", NO_FILTERS, WINDOW, "en"),
    );
  });
});
