// The page of a species: its portrait and numbers, its detections in the
// range, and the links that lead there; from the recorded answers of a real
// station.
import { expect, test } from "@playwright/test";
import { asked, onPhone, playBack, recorded, type Schemas } from "./api.ts";

const portrait = recorded.portrait;
const path = `/discover/species/${portrait.id}`;
const model = recorded.detections.season.items[0];
if (!model) throw new Error("the recording holds no detection");
/**
 * Detections of the species. The recording holds the newest detections of
 * the season, which need not be of the species heard most; these are the
 * recorded ones renamed.
 */
const detections: Schemas["Detection"][] = recorded.detections.season.items
  .slice(0, 3)
  .map((item) => ({
    ...item,
    species_id: portrait.id,
    common_name: portrait.common_name,
    scientific_name: portrait.scientific_name,
  }));

test("a species has a page with its numbers and its detections in the range", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await playBack(page);
  await page.route("**/api/v1/detections?**", async (route) => {
    const params = new URL(route.request().url()).searchParams;
    if (params.get("species_id") !== portrait.id) return route.fallback();
    await route.fulfill({ json: { items: detections, next_cursor: null } });
  });
  const timeline = asked(page, "/stats/detections/timeline", { species_id: portrait.id });
  const heatmap = asked(page, "/stats/detections/heatmap", { species_id: portrait.id });
  await page.goto(`${path}?range=season`);
  await timeline;
  await heatmap;
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(portrait.common_name);
  await expect(page.getByTestId("species-scientific")).toHaveText(portrait.scientific_name);
  const count = new Intl.NumberFormat("en").format(portrait.stats?.detection_count ?? 0);
  await expect(page.getByTestId("species-stats")).toContainText(count);
  await expect(page.getByTestId("species-stats")).toContainText("Bird");

  // A detection of the species opens as any detection, without a link to this page.
  const rows = page.getByTestId("species-detections").getByRole("button");
  await expect(rows).toHaveCount(detections.length);
  await rows.first().click();
  const shown = page
    .getByTestId(phone ? "inspector-sheet" : "inspector")
    .getByTestId("detection-details");
  await expect(shown).toContainText(portrait.common_name);
  await expect(shown.getByRole("link", { name: "About this species" })).toHaveCount(0);
});

test("the page belongs to Discover and leads back there with the species as filter", async ({
  page,
}, testInfo) => {
  await playBack(page);
  await page.goto(`${path}?range=season`);
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(portrait.common_name);
  if (!onPhone(testInfo.project.name)) {
    await expect(page.getByTestId("menu").getByRole("link", { name: "Discover" })).toHaveAttribute(
      "aria-current",
      "page",
    );
  }
  await page.getByRole("link", { name: "Open in Discover" }).click();
  await expect(page).toHaveURL(new RegExp(`/discover\\?range=season&species=${portrait.id}$`));
  await expect(page.getByTestId("filter-species")).toHaveValue(portrait.id);
});

test("the most heard species and a detection lead to the page of the species", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const first = recorded.detections.season.items[0];
  if (!first) throw new Error("the recording holds no detection");
  await playBack(page);
  await page.goto("/?range=season");
  await page.getByTestId("top-species").getByRole("link").first().click();
  await expect(page).toHaveURL(new RegExp(`${path}\\?range=season$`));
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(portrait.common_name);

  await page.goto("/?range=season");
  await page.getByTestId("latest-detections").getByRole("button").first().click();
  await page
    .getByTestId(phone ? "inspector-sheet" : "inspector")
    .getByRole("link", { name: "About this species" })
    .click();
  await expect(page).toHaveURL(new RegExp(`/discover/species/${first.species_id}\\?range=season$`));
});

test("an address that names no species of the station says so", async ({ page }) => {
  await playBack(page);
  await page.goto("/discover/species/no-such-bird");
  await expect(page.getByText("The station knows no such species")).toBeVisible();
});
