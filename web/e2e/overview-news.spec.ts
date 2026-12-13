// Overview new-species drilldown and analysis backlog (gw1):
// - R1: Overview's new-species count links to Discover › Species narrowed to
//   new species for the same period, ordered newest first (-first_detected_at),
//   stopping paging at the first older species, and marking new cards in text.
// - R2: Overview's Analysis tile shows total and per-analyzer pending counts,
//   marks switched-off analyzers as off, derives its state from API components
//   and alerts without client-side count thresholds, and links to Modules.
import { expect, test } from "@playwright/test";
import { asked, playBack } from "./api.ts";
import {
  gw1AnalysisLaggingAlerts,
  gw1AnalysisModules,
  gw1AnalysisModulesAllOff,
  gw1AnalysisStalledAlerts,
  gw1AnalysisStatusAllOff,
  gw1AnalysisStatusFailed,
  gw1AnalysisStatusIdle,
  gw1SeasonMixedSpecies,
  gw1SeasonNewSpeciesPages,
  gw1SeasonNewSpeciesSummary,
  reported,
} from "./reported.ts";

test("Overview new-species link opens matching new species, stops paging at older ones, and marks cards", async ({
  page,
}) => {
  await playBack(page, {
    ...reported,
    "/stats/summary": gw1SeasonNewSpeciesSummary,
  });

  const newModeCursors: (string | null)[] = [];
  await page.route("**/api/v1/species*", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname !== "/api/v1/species") return route.fallback();

    // Without from/to: newest-first head walk for `new=1`.
    if (!url.searchParams.has("from") && !url.searchParams.has("to")) {
      expect(url.searchParams.get("sort")).toBe("-first_detected_at");
      const cursor = url.searchParams.get("cursor");
      newModeCursors.push(cursor);
      const body = gw1SeasonNewSpeciesPages[cursor ?? "first"] ?? { items: [], next_cursor: null };
      await route.fulfill({ json: body });
      return;
    }

    // With from/to: full season list in requested order.
    const items = [...gw1SeasonMixedSpecies];
    if (url.searchParams.get("sort") === "name") {
      items.sort((a, b) => a.common_name.localeCompare(b.common_name, "en"));
    }
    await route.fulfill({ json: { items, next_cursor: null } });
  });

  await page.goto("/?range=season");

  const link = page.getByTestId("new-species-link");
  await expect(link).toBeVisible();
  await expect(link).toContainText("New: 3");
  await expect(link).toHaveAccessibleName("New: 3 — show new species");
  await expect(link).toHaveAttribute("href", "/discover/species?range=season&order=first&new=1");

  await link.click();
  await expect(page).toHaveURL(/\/discover\/species\?range=season&order=first&new=1$/);

  const cards = page.getByTestId("species-card");
  await expect(cards).toHaveCount(gw1SeasonNewSpeciesSummary.new_species_count);
  await expect(page.getByTestId("list-shown")).toHaveText("All shown: 3");
  await expect(page.getByRole("button", { name: "Show more" })).toHaveCount(0);

  // Page 2 held the first returning species, so page 3 (`gw1-p3`) was never fetched.
  expect(newModeCursors).toEqual([null, "gw1-p2"]);

  // Every card in the narrowed view carries a visible text label, not colour alone.
  for (const card of await cards.all()) {
    await expect(card.getByTestId("species-new-badge")).toHaveText("New");
  }

  // Unchecking the filter by keyboard shows returning species too, without the New badge.
  const checkbox = page.getByTestId("species-new-only");
  await expect(checkbox).toBeChecked();
  await checkbox.focus();
  await page.keyboard.press("Space");
  await expect(checkbox).not.toBeChecked();
  await expect(page).toHaveURL(/\/discover\/species\?range=season&order=first$/);

  await expect(cards).toHaveCount(gw1SeasonMixedSpecies.length);
  await expect(page.getByTestId("species-new-badge")).toHaveCount(3);

  const returningCard = cards.filter({ hasText: gw1SeasonMixedSpecies[3]?.common_name ?? "" });
  await expect(returningCard).toBeVisible();
  await expect(returningCard.getByTestId("species-new-badge")).toHaveCount(0);
});

test("period with zero new species agrees between Overview and species grid on recorded data", async ({
  page,
}) => {
  await playBack(page, reported);
  await page.goto("/?range=7d");

  const link = page.getByTestId("new-species-link");
  await expect(link).toContainText("New: 0");
  await link.click();

  await expect(page).toHaveURL(/\/discover\/species\?range=7d&order=first&new=1$/);
  await expect(page.getByTestId("species-card")).toHaveCount(0);
  await expect(page.getByTestId("species-none")).toHaveText("No new species in this range.");
});

test("species order -first_detected_at lives in the URL and survives reload, and analyzer carries from Overview", async ({
  page,
}) => {
  await playBack(page, {
    ...reported,
    "/modules": gw1AnalysisModules,
  });

  await page.goto("/discover/species?range=season");
  const request = asked(page, "/species", { sort: "-first_detected_at" });
  await page.getByTestId("species-order").selectOption("first");
  await request;
  await expect(page).toHaveURL(/[?&]order=first\b/);

  await page.reload();
  await expect(page.getByTestId("species-order")).toHaveValue("first");

  // Overview carries an active analyzer filter onto the new-species link.
  await page.goto("/?range=season&analyzer=birdnet");
  await expect(page.getByTestId("new-species-link")).toHaveAttribute(
    "href",
    "/discover/species?range=season&analyzer=birdnet&order=first&new=1",
  );
});

test("Discover Statistics new-species count links to the same filtered species grid for the period", async ({
  page,
}) => {
  await playBack(page, {
    ...reported,
    "/modules": gw1AnalysisModules,
    "/stats/summary": gw1SeasonNewSpeciesSummary,
  });
  await page.route("**/api/v1/species*", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname !== "/api/v1/species") return route.fallback();
    if (!url.searchParams.has("from") && !url.searchParams.has("to")) {
      const cursor = url.searchParams.get("cursor");
      const body = gw1SeasonNewSpeciesPages[cursor ?? "first"] ?? { items: [], next_cursor: null };
      await route.fulfill({ json: body });
      return;
    }
    await route.fulfill({ json: { items: gw1SeasonMixedSpecies, next_cursor: null } });
  });

  await page.goto("/discover/statistics?range=season");
  const link = page.getByTestId("statistics-species").getByTestId("new-species-link");
  await expect(link).toBeVisible();
  await expect(link).toContainText("New: 3");
  await expect(link).toHaveAccessibleName("New: 3 — show new species");
  await expect(link).toHaveAttribute("href", "/discover/species?range=season&order=first&new=1");

  await link.click();
  await expect(page).toHaveURL(/\/discover\/species\?range=season&order=first&new=1$/);
  await expect(page.getByTestId("species-new-only")).toBeChecked();
  await expect(page.getByTestId("species-card")).toHaveCount(
    gw1SeasonNewSpeciesSummary.new_species_count,
  );

  // Keeps active analyzer and group alongside the period on the statistics link.
  await page.goto("/discover/statistics?range=season&analyzer=birdnet&group=birds");
  await expect(
    page.getByTestId("statistics-species").getByTestId("new-species-link"),
  ).toHaveAttribute(
    "href",
    "/discover/species?range=season&analyzer=birdnet&order=first&new=1&group=birds",
  );
});

test("Overview Analysis tile shows total, per-analyzer counts, switched-off analyzers, and links to Modules", async ({
  page,
}) => {
  await playBack(page, {
    ...reported,
    "/modules": gw1AnalysisModules,
    "/alerts": { items: [], next_cursor: null },
  });

  await page.goto("/?range=season");
  const tile = page.getByTestId("tile-analysis");
  await expect(tile).toBeVisible();
  await expect(tile).toHaveAttribute("data-tile-state", "ok");
  await expect(tile.locator('[data-tone="success"]')).toBeVisible();
  await expect(tile).toContainText("OK");
  await expect(tile).toContainText("3");
  await expect(tile).toContainText("Recordings waiting");
  await expect(tile).toContainText("BirdNET: 3 waiting");
  await expect(tile).toContainText("BatDetect: Off");
  await expect(tile).not.toContainText("BatDetect: 0 waiting");
  await expect(tile).not.toContainText("Upload");

  // Operational Analysis tile sits before range counts on every viewport.
  const analysisBox = await tile.boundingBox();
  const detectionsBox = await page.getByTestId("tile-detections").boundingBox();
  expect(analysisBox).not.toBeNull();
  expect(detectionsBox).not.toBeNull();
  if (analysisBox && detectionsBox) {
    expect(analysisBox.y).toBeLessThan(detectionsBox.y);
  }

  await tile.click();
  await expect(page).toHaveURL(/\/station\/modules\?range=season$/);
  await expect(page.getByTestId("modules")).toBeVisible();
});

test("Analysis tile says Nothing waiting when 0 wait, shows Switched off when all off, and invents no threshold", async ({
  page,
}) => {
  // 0 waiting with an active analyzer says so in words.
  await playBack(page, {
    ...reported,
    "/station/status": gw1AnalysisStatusIdle,
    "/alerts": { items: [], next_cursor: null },
  });
  await page.goto("/");
  const tile = page.getByTestId("tile-analysis");
  await expect(tile).toHaveAttribute("data-tile-state", "ok");
  await expect(tile).toContainText("0");
  await expect(tile).toContainText("Nothing waiting");

  // High pending_count without an analysis alert or failed component stays ok (no client threshold).
  await page.unrouteAll();
  await playBack(page, {
    ...reported,
    "/station/status": { ...gw1AnalysisStatusIdle, analysis: { pending_count: 500 } },
    "/alerts": { items: [], next_cursor: null },
  });
  await page.reload();
  await expect(tile).toHaveAttribute("data-tile-state", "ok");
  await expect(tile).toContainText("500");

  // All analyzers switched off: neutral tile state, "Switched off", never "0 waiting".
  await page.unrouteAll();
  await playBack(page, {
    ...reported,
    "/station/status": gw1AnalysisStatusAllOff,
    "/modules": gw1AnalysisModulesAllOff,
    "/alerts": { items: [], next_cursor: null },
  });
  await page.reload();
  await expect(tile).toHaveAttribute("data-tile-state", "neutral");
  await expect(tile.locator('[data-tone="neutral"]')).toBeVisible();
  await expect(tile).toContainText("Switched off");
  await expect(tile).toContainText("BirdNET: Off");
  await expect(tile).toContainText("BatDetect: Off");
  await expect(tile).not.toContainText("0 waiting");
});

test("Analysis tile reflects API alerts, component failure and unavailability", async ({
  page,
}) => {
  // Active analysis.lagging alert -> attention (warning).
  await playBack(page, {
    ...reported,
    "/alerts": gw1AnalysisLaggingAlerts,
  });
  await page.goto("/");
  const tile = page.getByTestId("tile-analysis");
  await expect(tile).toHaveAttribute("data-tile-state", "warning");
  await expect(tile.locator('[data-tone="warning"]')).toBeVisible();
  await expect(tile).toContainText("Lagging");

  // Active analysis.stalled alert -> attention (warning).
  await page.unrouteAll();
  await playBack(page, {
    ...reported,
    "/alerts": gw1AnalysisStalledAlerts,
  });
  await page.reload();
  await expect(tile).toHaveAttribute("data-tile-state", "warning");
  await expect(tile).toContainText("Stalled");

  // Failed analysis component -> problem (critical).
  await page.unrouteAll();
  await playBack(page, {
    ...reported,
    "/station/status": gw1AnalysisStatusFailed,
    "/alerts": { items: [], next_cursor: null },
  });
  await page.reload();
  await expect(tile).toHaveAttribute("data-tile-state", "critical");
  await expect(tile.locator('[data-tone="danger"]')).toBeVisible();
  await expect(tile).toContainText("Failed");
  await expect(tile).toContainText("14");

  // Unavailable live status -> empty state, unknown badge, no alert role.
  await page.unrouteAll();
  await playBack(page);
  await page.reload();
  await expect(tile).toHaveAttribute("data-tile-state", "unknown");
  await expect(tile.locator('[data-state="unavailable"]')).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
});

test("stale live status turns the Analysis tile unknown with no green mark", async ({ page }) => {
  await playBack(
    page,
    {
      ...reported,
      "/modules": gw1AnalysisModules,
      "/alerts": { items: [], next_cursor: null },
    },
    { ticking: true },
  );
  await page.goto("/");
  const tile = page.getByTestId("tile-analysis");
  await expect(tile).toHaveAttribute("data-tile-state", "ok");
  await expect(tile).toContainText("3");

  await page.route("**/api/v1/**", (route) => route.abort());
  await page.clock.runFor(30_000);
  await expect(tile).toHaveAttribute("data-tile-state", "unknown");
  await expect(tile.locator('[data-tone="unknown"]')).toBeVisible();
  await expect(tile).toContainText("Not current");
  await expect(tile.getByTestId("analysis-detail")).toContainText("Last reported:");
  await expect(tile.locator('[data-tone="success"]')).toHaveCount(0);
});

test("German locale renders localized Analysis tile and new-species controls", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("silvasonic.locale", "de"));
  await playBack(page, {
    ...reported,
    "/modules": gw1AnalysisModules,
    "/alerts": { items: [], next_cursor: null },
    "/stats/summary": gw1SeasonNewSpeciesSummary,
  });
  await page.route("**/api/v1/species*", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname !== "/api/v1/species") return route.fallback();
    const cursor = url.searchParams.get("cursor");
    const body = gw1SeasonNewSpeciesPages[cursor ?? "first"] ?? { items: [], next_cursor: null };
    await route.fulfill({ json: body });
  });

  await page.goto("/?range=season");
  const analysis = page.getByTestId("tile-analysis");
  await expect(analysis).toContainText("Analyse");
  await expect(analysis).toContainText("Aufnahmen warten");
  await expect(analysis).toContainText("BirdNET: 3 wartend");
  await expect(analysis).toContainText("BatDetect: Aus");

  const link = page.getByTestId("new-species-link");
  await expect(link).toContainText("Neu: 3");
  await link.click();

  await expect(page.getByTestId("species-new-only")).toBeChecked();
  await expect(page.getByTestId("species-filters")).toContainText("Nur neu in diesem Zeitraum");
  await expect(page.getByTestId("species-order")).toContainText("Neueste Ersterkennung");
  await expect(page.getByTestId("species-new-badge").first()).toHaveText("Neu");
});
