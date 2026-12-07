// Discover: the detections of the range as a list, the animal group, the
// filters in the address and in the requests, and the next detections on
// demand; from the recorded answers of a real station.
import { expect, type Page, test } from "@playwright/test";
import { asked, categoryOf, onPhone, playBack, recorded, type Schemas } from "./api.ts";

const season = recorded.detections.season.items;
const FILTERED_NONE = "No detection in this range matches the filters.";

function rows(page: Page) {
  return page.getByTestId("discover-detections").getByRole("button");
}

test("the list holds the detections of the range, newest first", async ({ page }, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await playBack(page);
  await page.goto("/discover?range=season");
  await expect(rows(page)).toHaveCount(season.length);
  await expect(rows(page).first()).toContainText(season[0]?.common_name ?? "");
  if (phone) {
    // The page follows the time range: the chip under the title sets it.
    await expect(page.getByTestId("range-chip")).toContainText("Season");
  } else {
    await expect(rows(page).first()).toContainText(season[0]?.scientific_name ?? "");
    await expect(
      page.getByTestId("range-control").getByRole("radio", { name: "Season" }),
    ).toHaveAttribute("aria-checked", "true");
  }
});

test("a row opens in the details with its clip", async ({ page }, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await playBack(page);
  await page.goto("/discover?range=season");
  await rows(page).nth(3).click();
  const shown = page
    .getByTestId(phone ? "inspector-sheet" : "inspector")
    .getByTestId("detection-details");
  await expect(shown).toContainText(season[3]?.common_name ?? "");
  await expect(shown.getByRole("button", { name: "Play clip" })).toBeVisible();
});

test("an animal group shows the detections of its species", async ({ page }) => {
  const ofBirds = season.filter((item) => categoryOf(item.species_id) === "bird");
  await playBack(page);
  await page.goto("/discover?range=season");
  await expect(rows(page)).toHaveCount(season.length);

  const groups = page.getByTestId("discover-groups");
  const species = asked(page, "/species", { category: "bird", sort: "name" });
  const detections = asked(page, "/detections", { category: "bird" });
  await groups.getByRole("link", { name: "Birds" }).click();
  await expect(page).toHaveURL(/[?&]group=birds\b/);
  // Species names come in the language of the interface, here the tests' English.
  expect((await species).headers()["accept-language"]).toBe("en");
  await detections;
  await expect(groups.getByRole("link", { name: "Birds" })).toHaveAttribute("aria-current", "true");
  await expect(rows(page)).toHaveCount(ofBirds.length);
  await expect(rows(page).first()).toContainText(ofBirds[0]?.common_name ?? "");

  // No bat was detected: the page asks for bats and says there are none.
  const bats = asked(page, "/detections", { category: "bat" });
  await groups.getByRole("link", { name: "Bats" }).click();
  await bats;
  await expect(page.getByTestId("discover-none")).toHaveText(FILTERED_NONE);

  await page.getByRole("link", { name: "Reset filters" }).click();
  await expect(page).toHaveURL(/\/discover\?range=season$/);
  await expect(rows(page)).toHaveCount(season.length);
});

test("the filters are in the address and in the request, and survive a reload", async ({
  page,
}) => {
  const microphone = season[0]?.microphone_id ?? "";
  const sure = season.filter((item) => item.confidence >= 0.7);
  const engines = sure.filter((item) => item.species_id === "engine");
  await playBack(page);
  await page.goto("/discover?range=season");
  await expect(rows(page)).toHaveCount(season.length);

  // The slider starts at the lower least confidence of the analyzers (bats 0.5).
  await expect(page.getByTestId("filter-confidence")).toHaveAttribute("min", "0.5");
  let request = asked(page, "/detections", { min_confidence: "0.7" });
  await page.getByTestId("filter-confidence").focus();
  await page.keyboard.press("ArrowRight", { delay: 20 });
  await page.keyboard.press("ArrowRight", { delay: 20 });
  await page.keyboard.press("ArrowRight", { delay: 20 });
  await page.keyboard.press("ArrowRight", { delay: 20 });
  await request;
  await expect(page).toHaveURL(/[?&]confidence=0\.7\b/);
  await expect(rows(page)).toHaveCount(sure.length);

  request = asked(page, "/detections", { min_confidence: "0.7", microphone_id: microphone });
  await page.getByTestId("filter-microphone").selectOption(microphone);
  await request;

  request = asked(page, "/detections", { species_id: "engine", microphone_id: microphone });
  await page.getByTestId("filter-species").selectOption("engine");
  await request;
  await expect(rows(page)).toHaveCount(engines.length);

  request = asked(page, "/detections", { species_id: "engine", sort: "started_at" });
  await page.getByTestId("filter-sort").selectOption("oldest");
  await request;

  await page.reload();
  await expect(page.getByTestId("filter-species")).toHaveValue("engine");
  await expect(page.getByTestId("filter-microphone")).toHaveValue(microphone);
  await expect(page.getByTestId("filter-confidence")).toHaveValue("0.7");
  await expect(page.getByTestId("filter-confidence-value")).toHaveText("70% and above");
  await expect(page.getByTestId("filter-sort")).toHaveValue("oldest");
  await expect(rows(page)).toHaveCount(engines.length);

  // The order is no filter: resetting keeps it.
  await page.getByRole("link", { name: "Reset filters" }).click();
  await expect(page).toHaveURL(/\/discover\?range=season&sort=oldest$/);
  await expect(rows(page).first()).toContainText(season.at(-1)?.common_name ?? "");
});

test("the next detections are read on demand and added to the list", async ({ page }) => {
  const model = season[0];
  if (!model) throw new Error("the recording holds no detection");
  const many: Schemas["Detection"][] = Array.from({ length: 60 }, (_, index) => ({
    ...model,
    id: `00000000-0000-4000-8000-${String(index).padStart(12, "0")}`,
  }));
  await playBack(page);
  await page.route("**/api/v1/detections?**", async (route) => {
    const cursor = new URL(route.request().url()).searchParams.get("cursor");
    await route.fulfill({
      json:
        cursor === null
          ? { items: many.slice(0, 50), next_cursor: "after-50" }
          : { items: many.slice(50), next_cursor: null },
    });
  });
  await page.goto("/discover?range=season");
  await expect(rows(page)).toHaveCount(50);
  await expect(page.getByTestId("list-shown")).toHaveText("Shown: 50");
  const next = asked(page, "/detections", { cursor: "after-50", limit: "50" });
  await page.getByRole("button", { name: "Show more" }).click();
  await next;
  await expect(rows(page)).toHaveCount(60);
  await expect(page.getByTestId("list-shown")).toHaveText("All shown: 60");
  await expect(page.getByRole("button", { name: "Show more" })).toHaveCount(0);
});

test("a drag of the confidence slider reads the list once, when it lets go", async ({ page }) => {
  await playBack(page);
  const lists: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname === "/api/v1/detections") lists.push(url.search);
  });
  await page.goto("/discover?range=season");
  await expect(rows(page)).toHaveCount(season.length);
  const slider = page.getByTestId("filter-confidence");
  await slider.scrollIntoViewIfNeeded();
  const box = await slider.boundingBox();
  if (!box) throw new Error("the slider has no box");
  const before = lists.length;
  const y = box.y + box.height / 2;
  await page.mouse.move(box.x + 4, y);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width * 0.75, y, { steps: 12 });
  await page.mouse.up();
  await expect(page).toHaveURL(/[?&]confidence=0\.\d+/);
  const chosen = new URL(page.url()).searchParams.get("confidence");
  await expect(slider).toHaveValue(String(chosen));
  await expect(page.getByTestId("filter-confidence-value")).not.toHaveText("All");
  // Some time for a late second request, which must not come.
  await page.waitForTimeout(600);
  expect(lists.slice(before)).toEqual([expect.stringContaining(`min_confidence=${chosen}`)]);
});

test("a range without detections says so", async ({ page }) => {
  await playBack(page);
  await page.goto("/discover?range=7d");
  await expect(page.getByTestId("discover-none")).toHaveText("No detections in this range.");
  await expect(page.getByRole("link", { name: "Reset filters" })).toHaveCount(0);
});

test("the least confidence is a slider from the station's floor, read once it rests", async ({
  page,
}) => {
  const floor = recorded.settings.bats?.min_confidence ?? 0;
  const birdsFloor = recorded.settings.birdnet?.min_confidence ?? 0;
  await playBack(page);
  const lists: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname === "/api/v1/detections") lists.push(url.search);
  });
  await page.goto("/discover?range=season");
  await expect(rows(page)).toHaveCount(season.length);
  const slider = page.getByTestId("filter-confidence");
  const value = page.getByTestId("filter-confidence-value");
  // It starts at the analyzers' least confidence today.
  await expect(slider).toHaveAttribute("min", String(floor));
  await expect(slider).toHaveAttribute("step", "0.05");
  await expect(value).toHaveText("All");
  await expect(slider).toHaveAttribute("aria-valuetext", "All");

  // Six steps by keyboard: the words follow each key, the list the last one
  // (that it is read once is the unit test's: slider.test.ts).
  const before = lists.length;
  const request = asked(page, "/detections", { min_confidence: "0.8" });
  await slider.focus();
  for (let step = 0; step < 6; step += 1) await page.keyboard.press("ArrowRight");
  await expect(value).toHaveText("80% and above");
  await request;
  await expect(page).toHaveURL(/[?&]confidence=0\.8\b/);
  await expect(rows(page)).toHaveCount(season.filter((item) => item.confidence >= 0.8).length);
  await expect(slider).toHaveValue("0.8");
  expect(lists.slice(before).at(-1)).toContain("min_confidence=0.8");

  // Home is All again: the filter leaves the address and the request.
  const all = page.waitForRequest(
    (next) =>
      new URL(next.url()).pathname === "/api/v1/detections" &&
      !new URL(next.url()).searchParams.has("min_confidence"),
  );
  await page.keyboard.press("Home");
  await all;
  await expect(value).toHaveText("All");
  await expect(page).not.toHaveURL(/confidence=/);
  await expect(rows(page)).toHaveCount(season.length);

  // Birds start at BirdNET's least confidence, a link below it keeps its value:
  // older detections may lie there, from before the threshold was raised.
  await page.goto("/discover?range=season&group=birds");
  await expect(slider).toHaveAttribute("min", String(birdsFloor));
  const older = asked(page, "/detections", { min_confidence: "0.5" });
  await page.goto("/discover?range=season&group=birds&confidence=0.5");
  await older;
  await expect(slider).toHaveAttribute("min", "0.45");
  await expect(value).toHaveText("50% and above");
  // A former step above it still works.
  await page.goto("/discover?range=season&confidence=0.9");
  await expect(slider).toHaveValue("0.9");
  await expect(value).toHaveText("90% and above");
});
