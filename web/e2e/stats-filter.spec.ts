// Statistics filters by microphone and minimum confidence (gw2):
// R1 microphone filter on /discover/statistics and /discover/species/[id], hidden on 1-mic stations;
// R2 minimum-confidence threshold (whole tenths 0.1..0.9) on both pages;
// R3 honest notices next to every figure that cannot follow an active filter;
// R4 combination with category/analyzer filters, URL survival, and unknown microphone handling.
import { expect, type Page, test } from "@playwright/test";
import { onPhone, playBack, recorded, type Schemas } from "./api.ts";
import { reported, statsConfidence, statsMicrophones } from "./reported.ts";

const [MIC_NORTH, MIC_SOUTH] = statsMicrophones.items;
if (!MIC_NORTH || !MIC_SOUTH) throw new Error("statsMicrophones fixture needs two microphones");

const REMOVED_MIC_ID = "01a2474a-0000-7000-8000-000000000099";

const TWO_ANALYZERS_MODULES: Schemas["ModulePage"] = {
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
  ],
  next_cursor: null,
};

interface ExpectedRequest {
  path: string;
  /** Exact query values expected; `null` asserts the query parameter is absent. */
  params: Record<string, string | null>;
}

/** Waits for one matching request per entry. */
function waitAll(page: Page, entries: readonly ExpectedRequest[]): Promise<unknown[]> {
  return Promise.all(
    entries.map((entry) =>
      page.waitForRequest((request) => {
        const url = new URL(request.url());
        if (url.pathname !== `/api/v1${entry.path}`) return false;
        return Object.entries(entry.params).every(([key, expected]) =>
          expected === null ? !url.searchParams.has(key) : url.searchParams.get(key) === expected,
        );
      }),
    ),
  );
}

async function pickGroup(page: Page, phone: boolean, name: string): Promise<void> {
  if (phone) {
    await expect(page.getByTestId("discover-groups")).toHaveAttribute("data-mode", "menu");
    await page.getByTestId("discover-groups-trigger").click();
    const menu = page.getByTestId("discover-groups-menu");
    await expect(menu).toBeVisible();
    await menu.getByRole("menuitemradio", { name }).click();
  } else {
    await page.getByTestId("discover-groups").getByRole("link", { name }).click();
  }
}

test("statistics passes microphone_id to timeline, heatmap and confidence, omits it for all, and marks unfiltered figures", async ({
  page,
}, testInfo) => {
  await playBack(page, {
    ...reported,
    "/microphones": statsMicrophones,
    "/stats/detections/confidence": statsConfidence,
  });

  const nonMicRequests: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname === "/api/v1/stats/summary" || url.pathname === "/api/v1/species") {
      if (url.searchParams.has("microphone_id")) {
        nonMicRequests.push(`${url.pathname}${url.search}`);
      }
    }
  });

  const initial = waitAll(page, [
    { path: "/stats/summary", params: { microphone_id: null } },
    { path: "/stats/detections/timeline", params: { microphone_id: null } },
    { path: "/stats/detections/heatmap", params: { microphone_id: null } },
    { path: "/stats/detections/confidence", params: { microphone_id: null } },
    { path: "/species", params: { sort: "-detection_count", microphone_id: null } },
    { path: "/species", params: { sort: "detection_count", microphone_id: null } },
  ]);
  await page.goto("/discover/statistics?range=season");
  await initial;

  const picker = page.getByTestId("filter-microphone");
  await expect(picker).toBeVisible();
  await expect(picker.locator("option")).toHaveText([
    "All microphones",
    "Meadow North",
    "Ridge South",
  ]);
  await expect(page.getByTestId("statistics-detections-all-mics")).toHaveCount(0);
  await expect(page.getByTestId("statistics-species-all-mics")).toHaveCount(0);
  await expect(page.getByTestId("statistics-top-all-mics")).toHaveCount(0);
  await expect(page.getByTestId("statistics-rarest-all-mics")).toHaveCount(0);

  // Choosing a microphone passes microphone_id to timeline, heatmap and confidence,
  // and marks summary tiles and species lists as still counting all microphones.
  const narrowed = waitAll(page, [
    { path: "/stats/detections/timeline", params: { microphone_id: MIC_NORTH.id } },
    { path: "/stats/detections/heatmap", params: { microphone_id: MIC_NORTH.id } },
    { path: "/stats/detections/confidence", params: { microphone_id: MIC_NORTH.id } },
  ]);
  await picker.selectOption(MIC_NORTH.id);
  await narrowed;
  await expect(page).toHaveURL(new RegExp(`[?&]microphone=${MIC_NORTH.id}\\b`));

  await expect(page.getByTestId("statistics-detections-all-mics")).toHaveText(
    "Counts all microphones",
  );
  await expect(page.getByTestId("statistics-species-all-mics")).toHaveText(
    "Counts all microphones",
  );
  await expect(page.getByTestId("statistics-top-all-mics")).toHaveText("Counts all microphones");
  await expect(page.getByTestId("statistics-rarest-all-mics")).toHaveText("Counts all microphones");
  await expect(page.getByTestId("statistics-confidence-all-levels")).toHaveCount(0);

  // Opening a timeline bar on desktop shows the active microphone in the period inspector.
  if (!onPhone(testInfo.project.name)) {
    const timeline = page.getByRole("application").first();
    await expect(timeline.locator("svg path").first()).toBeAttached();
    await timeline.focus();
    await page.keyboard.press("End");
    await page.keyboard.press("Enter");
    const period = page.getByTestId("inspector").getByTestId("period-details");
    await expect(period).toBeVisible();
    await expect(period).toContainText("Microphone");
    await expect(period).toContainText("Meadow North");
  }

  // Reload reproduces the filter and keeps the unfiltered-figure notices.
  const reloaded = waitAll(page, [
    { path: "/stats/detections/timeline", params: { microphone_id: MIC_NORTH.id } },
    { path: "/stats/detections/heatmap", params: { microphone_id: MIC_NORTH.id } },
    { path: "/stats/detections/confidence", params: { microphone_id: MIC_NORTH.id } },
  ]);
  await page.reload();
  await reloaded;
  await expect(picker).toHaveValue(MIC_NORTH.id);
  await expect(page.getByTestId("statistics-detections-all-mics")).toBeVisible();
  await expect(page.getByTestId("statistics-species-all-mics")).toBeVisible();

  // Clearing back to "All microphones" omits microphone_id and removes every notice.
  const cleared = waitAll(page, [
    { path: "/stats/detections/timeline", params: { microphone_id: null } },
    { path: "/stats/detections/heatmap", params: { microphone_id: null } },
    { path: "/stats/detections/confidence", params: { microphone_id: null } },
  ]);
  await picker.selectOption("");
  await cleared;
  await expect(page).not.toHaveURL(/[?&]microphone=/);
  await expect(page.getByTestId("statistics-detections-all-mics")).toHaveCount(0);
  await expect(page.getByTestId("statistics-species-all-mics")).toHaveCount(0);
  await expect(page.getByTestId("statistics-top-all-mics")).toHaveCount(0);
  await expect(page.getByTestId("statistics-rarest-all-mics")).toHaveCount(0);

  expect(nonMicRequests).toEqual([]);
});

test("statistics passes min_confidence to summary, species, timeline and heatmap, marks confidence chart, and omits it for all", async ({
  page,
}) => {
  await playBack(page, {
    ...reported,
    "/microphones": statsMicrophones,
    "/stats/detections/confidence": statsConfidence,
  });

  await page.route("**/api/v1/stats/summary*", async (route) => {
    const url = new URL(route.request().url());
    const min = url.searchParams.get("min_confidence");
    const body: Schemas["StatsSummary"] =
      min === "0.7"
        ? {
            ...recorded.summary.season,
            detection_count: 64,
            species_count: 8,
            new_species_count: 2,
          }
        : recorded.summary.season;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(body),
    });
  });

  const confidenceHistWithMin: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (
      url.pathname === "/api/v1/stats/detections/confidence" &&
      url.searchParams.has("min_confidence")
    ) {
      confidenceHistWithMin.push(url.search);
    }
  });

  const initial = waitAll(page, [
    { path: "/stats/summary", params: { min_confidence: null } },
    { path: "/species", params: { sort: "-detection_count", min_confidence: null } },
    { path: "/species", params: { sort: "detection_count", min_confidence: null } },
    { path: "/stats/detections/timeline", params: { min_confidence: null } },
    { path: "/stats/detections/heatmap", params: { min_confidence: null } },
  ]);
  await page.goto("/discover/statistics?range=season");
  await initial;

  const slider = page.getByTestId("filter-confidence");
  const words = page.getByTestId("filter-confidence-value");
  await expect(slider).toHaveAttribute("min", "0.5");
  await expect(slider).toHaveAttribute("max", "0.9");
  await expect(slider).toHaveAttribute("step", "0.1");
  await expect(slider).toHaveAttribute("aria-valuetext", "All");
  await expect(words).toHaveText("All");
  await expect(page.getByTestId("statistics-detections")).toContainText("195");
  await expect(page.getByTestId("statistics-confidence-all-levels")).toHaveCount(0);

  // Two steps right from 0.5 -> 0.7 (whole tenths accepted by /stats/*).
  const narrowed = waitAll(page, [
    { path: "/stats/summary", params: { min_confidence: "0.7" } },
    { path: "/species", params: { sort: "-detection_count", min_confidence: "0.7" } },
    { path: "/species", params: { sort: "detection_count", min_confidence: "0.7" } },
    { path: "/stats/detections/timeline", params: { min_confidence: "0.7" } },
    { path: "/stats/detections/heatmap", params: { min_confidence: "0.7" } },
  ]);
  await slider.focus();
  await page.keyboard.press("ArrowRight", { delay: 20 });
  await page.keyboard.press("ArrowRight", { delay: 20 });
  await narrowed;

  await expect(page).toHaveURL(/[?&]confidence=0\.7\b/);
  await expect(words).toHaveText("70% and above");
  await expect(slider).toHaveAttribute("aria-valuetext", "70% and above");
  await expect(page.getByTestId("statistics-detections")).toContainText("64");
  await expect(page.getByTestId("statistics-species")).toContainText("8");
  await expect(page.getByTestId("statistics-confidence-all-levels")).toHaveText(
    "Shows all confidence levels",
  );

  // Reload reproduces the threshold from the URL.
  const reloaded = waitAll(page, [
    { path: "/stats/summary", params: { min_confidence: "0.7" } },
    { path: "/stats/detections/timeline", params: { min_confidence: "0.7" } },
    { path: "/stats/detections/heatmap", params: { min_confidence: "0.7" } },
  ]);
  await page.reload();
  await reloaded;
  await expect(slider).toHaveValue("0.7");
  await expect(words).toHaveText("70% and above");
  await expect(page.getByTestId("statistics-detections")).toContainText("64");
  await expect(page.getByTestId("statistics-confidence-all-levels")).toBeVisible();

  // Pressing Home returns to All, omits min_confidence and removes the notice.
  const cleared = waitAll(page, [
    { path: "/stats/summary", params: { min_confidence: null } },
    { path: "/species", params: { sort: "-detection_count", min_confidence: null } },
    { path: "/species", params: { sort: "detection_count", min_confidence: null } },
    { path: "/stats/detections/timeline", params: { min_confidence: null } },
    { path: "/stats/detections/heatmap", params: { min_confidence: null } },
  ]);
  await slider.focus();
  await page.keyboard.press("Home");
  await cleared;

  await expect(page).not.toHaveURL(/[?&]confidence=/);
  await expect(words).toHaveText("All");
  await expect(page.getByTestId("statistics-detections")).toContainText("195");
  await expect(page.getByTestId("statistics-confidence-all-levels")).toHaveCount(0);

  expect(confidenceHistWithMin).toEqual([]);
});

test("species page passes microphone_id and min_confidence to charts, list and export, marks all-time panel, and omits them for all", async ({
  page,
}) => {
  const portrait = recorded.portrait;
  await playBack(page, {
    ...reported,
    "/microphones": statsMicrophones,
  });

  const initial = waitAll(page, [
    { path: "/stats/detections/timeline", params: { microphone_id: null, min_confidence: null } },
    { path: "/stats/detections/heatmap", params: { microphone_id: null, min_confidence: null } },
    { path: "/detections", params: { microphone_id: null, min_confidence: null } },
  ]);
  await page.goto(`/discover/species/${portrait.id}?range=season`);
  await initial;

  const picker = page.getByTestId("filter-microphone");
  const slider = page.getByTestId("filter-confidence");
  const words = page.getByTestId("filter-confidence-value");
  await expect(picker).toBeVisible();
  // Bird species starts at BirdNET's floor (0.65) rounded down to a whole tenth (0.6).
  await expect(slider).toHaveAttribute("min", "0.6");
  await expect(slider).toHaveAttribute("max", "0.9");
  await expect(slider).toHaveAttribute("step", "0.1");
  await expect(words).toHaveText("All");
  await expect(page.getByTestId("species-stats-scope")).toHaveCount(0);

  // Filter by microphone.
  const withMic = waitAll(page, [
    {
      path: "/stats/detections/timeline",
      params: { microphone_id: MIC_NORTH.id, min_confidence: null },
    },
    {
      path: "/stats/detections/heatmap",
      params: { microphone_id: MIC_NORTH.id, min_confidence: null },
    },
    { path: "/detections", params: { microphone_id: MIC_NORTH.id, min_confidence: null } },
  ]);
  await picker.selectOption(MIC_NORTH.id);
  await withMic;
  await expect(page).toHaveURL(new RegExp(`[?&]microphone=${MIC_NORTH.id}\\b`));
  await expect(page.getByTestId("species-stats-scope")).toHaveText("Counts all microphones");

  // Combine with minimum confidence (0.6 -> 0.8 via two ArrowRight steps).
  const withBoth = waitAll(page, [
    {
      path: "/stats/detections/timeline",
      params: { microphone_id: MIC_NORTH.id, min_confidence: "0.8" },
    },
    {
      path: "/stats/detections/heatmap",
      params: { microphone_id: MIC_NORTH.id, min_confidence: "0.8" },
    },
    { path: "/detections", params: { microphone_id: MIC_NORTH.id, min_confidence: "0.8" } },
  ]);
  await slider.focus();
  await page.keyboard.press("ArrowRight", { delay: 20 });
  await page.keyboard.press("ArrowRight", { delay: 20 });
  await withBoth;
  await expect(page).toHaveURL(new RegExp(`[?&]microphone=${MIC_NORTH.id}\\b`));
  await expect(page).toHaveURL(/[?&]confidence=0\.8\b/);
  await expect(words).toHaveText("80% and above");
  await expect(page.getByTestId("species-stats-scope")).toHaveText(
    "Counts all microphones and all confidence levels",
  );

  // Export and "Open in Discover" carry both filters.
  await page.getByTestId("species-export").click();
  const csvHref = await page.getByTestId("species-export-csv").getAttribute("href");
  expect(csvHref).toContain(`microphone_id=${MIC_NORTH.id}`);
  expect(csvHref).toContain("min_confidence=0.8");
  await page.keyboard.press("Escape");

  const discoverHref = await page
    .getByRole("link", { name: "Open in Discover" })
    .getAttribute("href");
  expect(discoverHref).toContain(`microphone=${MIC_NORTH.id}`);
  expect(discoverHref).toContain("confidence=0.8");

  // Reload reproduces both filters.
  const reloaded = waitAll(page, [
    {
      path: "/stats/detections/timeline",
      params: { microphone_id: MIC_NORTH.id, min_confidence: "0.8" },
    },
    {
      path: "/stats/detections/heatmap",
      params: { microphone_id: MIC_NORTH.id, min_confidence: "0.8" },
    },
    { path: "/detections", params: { microphone_id: MIC_NORTH.id, min_confidence: "0.8" } },
  ]);
  await page.reload();
  await reloaded;
  await expect(picker).toHaveValue(MIC_NORTH.id);
  await expect(slider).toHaveValue("0.8");
  await expect(page.getByTestId("species-stats-scope")).toHaveText(
    "Counts all microphones and all confidence levels",
  );

  // Clear microphone while keeping confidence.
  const confOnly = waitAll(page, [
    { path: "/stats/detections/timeline", params: { microphone_id: null, min_confidence: "0.8" } },
    { path: "/stats/detections/heatmap", params: { microphone_id: null, min_confidence: "0.8" } },
    { path: "/detections", params: { microphone_id: null, min_confidence: "0.8" } },
  ]);
  await picker.selectOption("");
  await confOnly;
  await expect(page).not.toHaveURL(/[?&]microphone=/);
  await expect(page.getByTestId("species-stats-scope")).toHaveText("Counts all confidence levels");

  // Clear confidence too -> no parameters and no notice.
  const cleared = waitAll(page, [
    { path: "/stats/detections/timeline", params: { microphone_id: null, min_confidence: null } },
    { path: "/stats/detections/heatmap", params: { microphone_id: null, min_confidence: null } },
    { path: "/detections", params: { microphone_id: null, min_confidence: null } },
  ]);
  await slider.focus();
  await page.keyboard.press("Home");
  await cleared;
  await expect(page).not.toHaveURL(/[?&]confidence=/);
  await expect(page.getByTestId("species-stats-scope")).toHaveCount(0);

  await page.getByTestId("species-export").click();
  const clearedHref = await page.getByTestId("species-export-csv").getAttribute("href");
  expect(clearedHref).not.toContain("microphone_id=");
  expect(clearedHref).not.toContain("min_confidence=");
});

test("a station with one microphone shows no microphone picker on statistics or species pages", async ({
  page,
}) => {
  await playBack(page, {
    ...reported,
    "/microphones": { items: [MIC_NORTH], next_cursor: null },
    "/stats/detections/confidence": statsConfidence,
  });

  const checks: readonly [string, string][] = [
    ["/discover/statistics?range=season", "discover-statistics"],
    [`/discover/species/${recorded.portrait.id}?range=season`, "species-portrait"],
  ];
  for (const [url, readyTestId] of checks) {
    const mics = page.waitForResponse(
      (response) => new URL(response.url()).pathname === "/api/v1/microphones",
    );
    await page.goto(url);
    await mics;
    await expect(page.getByTestId(readyTestId)).toBeVisible();
    await expect(page.getByTestId("filter-microphone")).toHaveCount(0);
    await expect(page.getByTestId("filter-confidence")).toBeVisible();
  }
});

test("microphone and confidence combine with category and analyzer filters and survive shared links", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await playBack(page, {
    ...reported,
    "/info": { ...recorded.info, capabilities: ["birdnet", "bats", "cloud_sync"] },
    "/modules": TWO_ANALYZERS_MODULES,
    "/microphones": statsMicrophones,
    "/stats/detections/confidence": statsConfidence,
  });

  const shared = waitAll(page, [
    {
      path: "/stats/summary",
      params: { category: "bird", analyzer: "birdnet", min_confidence: "0.8", microphone_id: null },
    },
    {
      path: "/stats/detections/timeline",
      params: {
        category: "bird",
        analyzer: "birdnet",
        microphone_id: MIC_SOUTH.id,
        min_confidence: "0.8",
      },
    },
    {
      path: "/stats/detections/heatmap",
      params: {
        category: "bird",
        analyzer: "birdnet",
        microphone_id: MIC_SOUTH.id,
        min_confidence: "0.8",
      },
    },
    {
      path: "/stats/detections/confidence",
      params: {
        category: "bird",
        analyzer: "birdnet",
        microphone_id: MIC_SOUTH.id,
        min_confidence: null,
      },
    },
  ]);

  await page.goto(
    `/discover/statistics?range=season&group=bird&analyzer=birdnet&microphone=${MIC_SOUTH.id}&confidence=0.8`,
  );
  await shared;

  await expect(page.getByTestId("filter-analyzer")).toHaveValue("birdnet");
  await expect(page.getByTestId("filter-microphone")).toHaveValue(MIC_SOUTH.id);
  await expect(page.getByTestId("filter-confidence")).toHaveValue("0.8");
  await expect(page.getByTestId("filter-confidence-value")).toHaveText("80% and above");
  await expect(page.getByTestId("statistics-detections-all-mics")).toBeVisible();
  await expect(page.getByTestId("statistics-confidence-all-levels")).toBeVisible();

  // Changing the category keeps analyzer, microphone and confidence in URL and requests.
  const switchedGroup = waitAll(page, [
    {
      path: "/stats/detections/timeline",
      params: {
        category: "amphibian",
        analyzer: "birdnet",
        microphone_id: MIC_SOUTH.id,
        min_confidence: "0.8",
      },
    },
    {
      path: "/stats/detections/heatmap",
      params: {
        category: "amphibian",
        analyzer: "birdnet",
        microphone_id: MIC_SOUTH.id,
        min_confidence: "0.8",
      },
    },
  ]);
  await pickGroup(page, phone, "Amphibians");
  await switchedGroup;

  await expect(page).toHaveURL(/[?&]group=amphibian\b/);
  await expect(page).toHaveURL(/[?&]analyzer=birdnet\b/);
  await expect(page).toHaveURL(new RegExp(`[?&]microphone=${MIC_SOUTH.id}\\b`));
  await expect(page).toHaveURL(/[?&]confidence=0\.8\b/);
});

test("an unknown microphone id in the URL shows unknown microphone with a clear action and sends no broken request", async ({
  page,
}) => {
  await playBack(page, {
    ...reported,
    "/microphones": statsMicrophones,
    "/stats/detections/confidence": statsConfidence,
  });

  const sentMicIds: string[] = [];
  const failedDataCalls: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname.startsWith("/api/v1/") && url.searchParams.has("microphone_id")) {
      sentMicIds.push(`${url.pathname}${url.search}`);
    }
  });
  page.on("response", (response) => {
    const url = new URL(response.url());
    const isDataPath =
      url.pathname.startsWith("/api/v1/stats/") ||
      url.pathname.startsWith("/api/v1/species") ||
      url.pathname.startsWith("/api/v1/detections") ||
      url.pathname.startsWith("/api/v1/microphones");
    if (
      url.pathname.startsWith("/api/v1/") &&
      (response.status() === 422 || (isDataPath && response.status() >= 400))
    ) {
      failedDataCalls.push(`${response.status()} ${url.pathname}${url.search}`);
    }
  });

  // 1. Removed UUID on /discover/statistics.
  const statsLoaded = waitAll(page, [
    { path: "/stats/detections/timeline", params: { microphone_id: null } },
    { path: "/stats/detections/heatmap", params: { microphone_id: null } },
    { path: "/stats/detections/confidence", params: { microphone_id: null } },
  ]);
  await page.goto(`/discover/statistics?range=season&microphone=${REMOVED_MIC_ID}`);
  await statsLoaded;

  const picker = page.getByTestId("filter-microphone");
  await expect(picker).toBeVisible();
  await expect(picker).toHaveValue(REMOVED_MIC_ID);
  await expect(picker.locator(`option[value="${REMOVED_MIC_ID}"]`)).toHaveText(
    "Unknown microphone",
  );
  const notice = page.getByTestId("stats-unknown-microphone");
  await expect(notice).toBeVisible();
  await expect(notice).toHaveAttribute("role", "status");
  await expect(notice).toContainText("unknown microphone");
  // All microphones are shown, so tiles do not display the single-microphone mismatch note.
  await expect(page.getByTestId("statistics-detections-all-mics")).toHaveCount(0);

  await page.getByTestId("stats-clear-microphone").click();
  await expect(page).not.toHaveURL(/[?&]microphone=/);
  await expect(notice).toHaveCount(0);
  await expect(picker).toHaveValue("");

  // 2. Unreadable non-UUID microphone id on a single-microphone station's species page.
  await page.route("**/api/v1/microphones*", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ items: [MIC_NORTH], next_cursor: null }),
    }),
  );
  const singleMicResponse = page.waitForResponse(
    (response) => new URL(response.url()).pathname === "/api/v1/microphones",
  );
  const speciesLoaded = waitAll(page, [
    { path: "/stats/detections/timeline", params: { microphone_id: null } },
    { path: "/stats/detections/heatmap", params: { microphone_id: null } },
    { path: "/detections", params: { microphone_id: null } },
  ]);
  await page.goto(`/discover/species/${recorded.portrait.id}?range=season&microphone=removed-mic`);
  await Promise.all([singleMicResponse, speciesLoaded]);

  await expect(picker).toBeVisible();
  await expect(picker).toHaveValue("removed-mic");
  await expect(picker.locator('option[value="removed-mic"]')).toHaveText("Unknown microphone");
  await expect(notice).toBeVisible();

  await page.getByTestId("stats-clear-microphone").click();
  await expect(page).not.toHaveURL(/[?&]microphone=/);
  await expect(notice).toHaveCount(0);
  // Single-microphone station hides the picker again once the unknown URL value is cleared.
  await expect(picker).toHaveCount(0);

  expect(sentMicIds).toEqual([]);
  expect(failedDataCalls).toEqual([]);
});
