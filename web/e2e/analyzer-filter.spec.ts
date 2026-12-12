// Analyzer filter (R1): Statistics, Overview, and species pages narrow their
// requests by the chosen analyzer in URL state, send no parameter for "all",
// and omit the picker when the station knows only one analyzer.
import { expect, type Page, test } from "@playwright/test";
import { playBack, recorded, type Schemas } from "./api.ts";

const CONFIDENCE: Schemas["DetectionConfidence"] = {
  items: Array.from({ length: 10 }, (_, band) => ({
    confidence_from: band / 10,
    confidence_to: (band + 1) / 10,
    detection_count: band >= 6 ? 10 - band : 0,
  })),
};

const TWO_ANALYZERS: Record<string, unknown> = {
  "/info": { ...recorded.info, capabilities: ["birdnet", "bats", "cloud_sync"] },
  "/modules": {
    items: [
      {
        id: "birdnet",
        category: "analysis",
        available: true,
        enabled: true,
        state: "running",
        message: null,
        updated_at: "2026-12-05T08:00:00Z",
        activity: {},
      },
      {
        id: "bats",
        category: "analysis",
        available: true,
        enabled: true,
        state: "running",
        message: null,
        updated_at: "2026-12-05T08:00:00Z",
        activity: {},
      },
      {
        id: "cloud_sync",
        category: "sync",
        available: true,
        enabled: true,
        state: "idle",
        message: null,
        updated_at: "2026-12-05T08:00:00Z",
        activity: {},
      },
    ],
    next_cursor: null,
  },
  "/stats/detections/confidence": CONFIDENCE,
};

interface ExpectedRequest {
  path: string;
  extra?: Record<string, string>;
}

/** Waits for one request per entry whose `analyzer` query equals `wanted` (`null` means absent). */
function waitAll(
  page: Page,
  entries: readonly (string | ExpectedRequest)[],
  wanted: string | null,
): Promise<unknown[]> {
  return Promise.all(
    entries.map((entry) => {
      const { path, extra } = typeof entry === "string" ? { path: entry, extra: undefined } : entry;
      return page.waitForRequest((request) => {
        const url = new URL(request.url());
        if (url.pathname !== `/api/v1${path}`) return false;
        const analyzerOk =
          wanted === null
            ? !url.searchParams.has("analyzer")
            : url.searchParams.get("analyzer") === wanted;
        if (!analyzerOk) return false;
        return (
          !extra ||
          Object.entries(extra).every(([key, value]) => url.searchParams.get(key) === value)
        );
      });
    }),
  );
}

const SUMMARY_BY_ANALYZER: Record<"all" | "birdnet" | "bats", Schemas["StatsSummary"]> = {
  all: {
    ...recorded.summary.season,
    recording_count: 48,
    recorded_duration_s: 480,
    detection_count: 142,
    species_count: 12,
    new_species_count: 3,
  },
  birdnet: {
    ...recorded.summary.season,
    recording_count: 48,
    recorded_duration_s: 480,
    detection_count: 123,
    species_count: 10,
    new_species_count: 2,
  },
  bats: {
    ...recorded.summary.season,
    recording_count: 48,
    recorded_duration_s: 480,
    detection_count: 19,
    species_count: 2,
    new_species_count: 1,
  },
};

async function routeSummaryByAnalyzer(page: Page): Promise<void> {
  await page.route("**/api/v1/stats/summary*", async (route) => {
    const url = new URL(route.request().url());
    const analyzer = url.searchParams.get("analyzer");
    const body =
      analyzer === "bats"
        ? SUMMARY_BY_ANALYZER.bats
        : analyzer === "birdnet"
          ? SUMMARY_BY_ANALYZER.birdnet
          : SUMMARY_BY_ANALYZER.all;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(body),
    });
  });
}

test("statistics sends the chosen analyzer to summary, stats and species and shows narrowed counts", async ({
  page,
}) => {
  await playBack(page, TWO_ANALYZERS);
  await routeSummaryByAnalyzer(page);
  const paths: readonly (string | ExpectedRequest)[] = [
    "/stats/summary",
    "/stats/detections/timeline",
    "/stats/detections/heatmap",
    "/stats/detections/confidence",
    { path: "/species", extra: { sort: "-detection_count" } },
    { path: "/species", extra: { sort: "detection_count" } },
  ];

  const initial = waitAll(page, paths, null);
  await page.goto("/discover/statistics?range=season");
  await initial;
  await expect(page.getByTestId("statistics-detections")).toContainText("142");
  await expect(page.getByTestId("statistics-species")).toContainText("12");
  await expect(page.getByTestId("statistics-species")).toContainText("New species: 3");

  const picker = page.getByTestId("filter-analyzer");
  await expect(picker).toBeVisible();
  await expect(picker.locator("option")).toHaveText(["All analyzers", "BirdNET", "BatDetect"]);

  const narrowed = waitAll(page, paths, "bats");
  await picker.selectOption("bats");
  await narrowed;
  await expect(page).toHaveURL(/[?&]analyzer=bats\b/);
  await expect(page.getByTestId("statistics-detections")).toContainText("19");
  await expect(page.getByTestId("statistics-detections")).not.toContainText("142");
  await expect(page.getByTestId("statistics-species")).toContainText("2");
  await expect(page.getByTestId("statistics-species")).toContainText("New species: 1");

  // Reload reproduces the filter from URL state and keeps the narrowed summary figures.
  const reloaded = waitAll(page, paths, "bats");
  await page.reload();
  await reloaded;
  await expect(picker).toHaveValue("bats");
  await expect(page.getByTestId("statistics-detections")).toContainText("19");
  await expect(page.getByTestId("statistics-species")).toContainText("2");

  // Switching back to "all" clears the URL param, omits analyzer, and restores unnarrowed totals.
  const cleared = waitAll(page, paths, null);
  await picker.selectOption("");
  await cleared;
  await expect(page).not.toHaveURL(/[?&]analyzer=/);
  await expect(page.getByTestId("statistics-detections")).toContainText("142");
  await expect(page.getByTestId("statistics-species")).toContainText("12");
});

test("overview sends the chosen analyzer to summary, stats, detections and species and shows narrowed counts", async ({
  page,
}) => {
  await playBack(page, TWO_ANALYZERS);
  await routeSummaryByAnalyzer(page);
  const paths = [
    "/stats/summary",
    "/stats/detections/timeline",
    "/stats/detections/heatmap",
    "/detections",
    "/species",
  ] as const;

  const initial = waitAll(page, paths, null);
  await page.goto("/?range=season");
  await initial;
  await expect(page.getByTestId("tile-detections")).toContainText("142");
  await expect(page.getByTestId("tile-species")).toContainText("12");
  await expect(page.getByTestId("tile-recorded")).toContainText("48");

  const picker = page.getByTestId("filter-analyzer");
  await expect(picker).toBeVisible();

  const narrowed = waitAll(page, paths, "birdnet");
  await picker.selectOption("birdnet");
  await narrowed;
  await expect(page).toHaveURL(/[?&]analyzer=birdnet\b/);
  await expect(page.getByTestId("tile-detections")).toContainText("123");
  await expect(page.getByTestId("tile-detections")).not.toContainText("142");
  await expect(page.getByTestId("tile-species")).toContainText("10");
  await expect(page.getByTestId("tile-species")).toContainText("New species: 2");
  await expect(page.getByTestId("tile-recorded")).toContainText("48");

  const cleared = waitAll(page, paths, null);
  await picker.selectOption("");
  await cleared;
  await expect(page).not.toHaveURL(/[?&]analyzer=/);
  await expect(page.getByTestId("tile-detections")).toContainText("142");
  await expect(page.getByTestId("tile-species")).toContainText("12");
});

test("species page sends the chosen analyzer to stats, detections and export and omits it for all", async ({
  page,
}) => {
  const portrait = recorded.portrait;
  await playBack(page, TWO_ANALYZERS);
  const paths = ["/stats/detections/timeline", "/stats/detections/heatmap", "/detections"] as const;

  const initial = waitAll(page, paths, null);
  await page.goto(`/discover/species/${portrait.id}?range=season`);
  await initial;

  const picker = page.getByTestId("filter-analyzer");
  await expect(picker).toBeVisible();

  const narrowed = waitAll(page, paths, "bats");
  await picker.selectOption("bats");
  await narrowed;
  await expect(page).toHaveURL(/[?&]analyzer=bats\b/);

  // Export carries the same analyzer filter.
  await page.getByTestId("species-export").click();
  const csvHref = await page.getByRole("menuitem", { name: "CSV" }).getAttribute("href");
  expect(csvHref).toContain("analyzer=bats");
  await page.keyboard.press("Escape");

  const cleared = waitAll(page, paths, null);
  await picker.selectOption("");
  await cleared;
  await expect(page).not.toHaveURL(/[?&]analyzer=/);
  await page.getByTestId("species-export").click();
  const clearedHref = await page.getByRole("menuitem", { name: "CSV" }).getAttribute("href");
  expect(clearedHref).not.toContain("analyzer=");
});

test("a station with one analyzer shows no picker on statistics, overview or species pages", async ({
  page,
}) => {
  await playBack(page, {
    "/modules": {
      items: [
        {
          id: "birdnet",
          category: "analysis",
          available: true,
          enabled: true,
          state: "running",
          message: null,
          updated_at: "2026-12-05T08:00:00Z",
          activity: {},
        },
      ],
      next_cursor: null,
    },
    "/stats/detections/confidence": CONFIDENCE,
  });

  const checks: readonly [string, string][] = [
    ["/discover/statistics?range=season", "discover-statistics"],
    ["/?range=season", "tile-detections"],
    [`/discover/species/${recorded.portrait.id}?range=season`, "species-portrait"],
  ];

  for (const [url, readyTestId] of checks) {
    const modules = page.waitForResponse(
      (response) => new URL(response.url()).pathname === "/api/v1/modules",
    );
    await page.goto(url);
    await modules;
    await expect(page.getByTestId(readyTestId)).toBeVisible();
    await expect(page.getByTestId("filter-analyzer")).toHaveCount(0);
  }
});
