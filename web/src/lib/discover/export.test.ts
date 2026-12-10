import { describe, expect, it } from "vitest";
import { exportHref, exportQuery } from "./export.ts";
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
  it("hides rejected detections by default, matching the list", () => {
    expect(exportQuery("csv", NO_FILTERS, WINDOW, "en")).toEqual({
      format: "csv",
      lang: "en",
      from: "2026-12-01T00:00:00.000Z",
      to: "2026-12-08T00:00:00.000Z",
      category: undefined,
      species_id: undefined,
      microphone_id: undefined,
      min_confidence: undefined,
      review_state: ["unreviewed", "confirmed"],
    });
  });

  it("carries every filter the list reads with", () => {
    const filters: Filters = {
      group: "bats",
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
