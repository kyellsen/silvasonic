// Discover: the detections of the range as a list, the animal group, the
// filters in the address and in the requests, and the next detections on
// demand; from the recorded answers of a real station.
import { expect, type Page, test } from "@playwright/test";
import { asked, categoryOf, clock, onPhone, playBack, recorded, type Schemas } from "./api.ts";

const ANIMALS = ["bird", "bat", "mammal", "amphibian", "reptile", "fish", "insect", "arachnid"];
const season = recorded.detections.season.items;
const animalSeason = season.filter((item) => ANIMALS.includes(categoryOf(item.species_id) ?? ""));
const FILTERED_NONE = "No detection in this range matches the filters.";
const UNVALIDATED_NOTE = "No accuracy is published for this group; treat a detection as a hint.";

function rows(page: Page) {
  return page.getByTestId("discover-detections").getByRole("button");
}

async function pickGroup(page: Page, phone: boolean, name: string | RegExp): Promise<void> {
  if (phone) {
    await page.getByTestId("discover-groups-trigger").click();
    const menu = page.getByTestId("discover-groups-menu");
    await expect(menu).toBeVisible();
    await menu.getByRole("menuitemradio", { name }).click();
  } else {
    await page.getByTestId("discover-groups").getByRole("link", { name }).click();
  }
}

async function expectNoHorizontalOverflow(page: Page): Promise<void> {
  const overflow = await page.evaluate(() => {
    const doc = document.documentElement;
    const main = document.querySelector("main");
    return {
      doc: doc.scrollWidth - doc.clientWidth,
      main: main ? main.scrollWidth - main.clientWidth : 0,
    };
  });
  expect(overflow.doc).toBeLessThanOrEqual(0);
  expect(overflow.main).toBeLessThanOrEqual(0);
}

test("the list holds the animal detections of the range, newest first, without sound classes", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await playBack(page);
  await page.goto("/discover?range=season");
  await expect(rows(page)).toHaveCount(animalSeason.length);
  await expect(rows(page).first()).toContainText(animalSeason[0]?.common_name ?? "");
  const list = page.getByTestId("discover-detections");
  await expect(list).not.toContainText("Engine");
  await expect(list).not.toContainText("Human voice");
  await expect(list).not.toContainText("Power tools");
  if (phone) {
    // The page follows the time range: the chip under the title sets it.
    await expect(page.getByTestId("range-chip")).toContainText("Season");
    await expectNoHorizontalOverflow(page);
  } else {
    await expect(rows(page).first()).toContainText(animalSeason[0]?.scientific_name ?? "");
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
  await expect(shown).toContainText(animalSeason[3]?.common_name ?? "");
  await expect(shown.getByRole("button", { name: "Play clip" })).toBeVisible();
});

test("the group switch follows the station's categories, sets sound classes apart, and marks unvalidated groups", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const ofBirds = season.filter((item) => categoryOf(item.species_id) === "bird");
  const ofAmphibians = season.filter((item) => categoryOf(item.species_id) === "amphibian");
  const ofHuman = season.filter((item) => categoryOf(item.species_id) === "human");
  await playBack(page);
  await page.goto("/discover?range=season");
  await expect(rows(page)).toHaveCount(animalSeason.length);
  await expect(page.getByTestId("unvalidated-notice")).toHaveCount(0);

  const groups = page.getByTestId("discover-groups");
  if (phone) {
    await expect(groups).toHaveAttribute("data-mode", "menu");
    await expect(page.getByTestId("discover-groups-trigger")).toContainText("All");
    await expect(
      page.getByTestId("discover-groups-trigger").getByTestId("group-unvalidated"),
    ).toHaveCount(0);
    await expectNoHorizontalOverflow(page);
    await page.getByTestId("discover-groups-trigger").click();
  } else {
    await expect(groups).toHaveAttribute("data-mode", "bar");
  }

  const scope = phone ? page.getByTestId("discover-groups-menu") : groups;
  const speciesItems = scope.getByTestId("discover-groups-species").locator("[data-group]");
  const soundClassItems = scope
    .getByTestId("discover-groups-sound-classes")
    .locator("[data-group]");
  await expect(speciesItems).toHaveCount(4);
  await expect(soundClassItems).toHaveCount(2);
  const speciesOrder = await speciesItems.evaluateAll((elements) =>
    elements.map((el) => el.getAttribute("data-group")),
  );
  const soundClassOrder = await soundClassItems.evaluateAll((elements) =>
    elements.map((el) => el.getAttribute("data-group")),
  );
  expect(speciesOrder).toEqual(["all", "bird", "amphibian", "insect"]);
  expect(soundClassOrder).toEqual(["human", "environment"]);
  await expect(scope.getByTestId("discover-groups-separator")).toBeVisible();
  await expect(scope.locator('[data-group="bat"]')).toHaveCount(0);

  // Benchmarked birds and "all" carry no unvalidated mark; unvalidated groups do.
  await expect(scope.locator('[data-group="all"]').getByTestId("group-unvalidated")).toHaveCount(0);
  await expect(scope.locator('[data-group="bird"]').getByTestId("group-unvalidated")).toHaveCount(
    0,
  );
  for (const unvalidated of ["amphibian", "insect", "human", "environment"]) {
    await expect(
      scope.locator(`[data-group="${unvalidated}"]`).getByTestId("group-unvalidated"),
    ).toHaveText("Unvalidated");
  }

  if (phone) {
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("discover-groups-menu")).toHaveCount(0);
  }

  // Choosing amphibians narrows the list with category=amphibian and shows the notice.
  const species = asked(page, "/species", { category: "amphibian", sort: "name" });
  const detections = asked(page, "/detections", { category: "amphibian" });
  await pickGroup(page, phone, "Amphibians");
  await expect(page).toHaveURL(/[?&]group=amphibian\b/);
  // Species names come in the language of the interface, here the tests' English.
  expect((await species).headers()["accept-language"]).toBe("en");
  await detections;
  await expect(rows(page)).toHaveCount(ofAmphibians.length);
  await expect(rows(page).first()).toContainText("European Tree Frog");
  await expect(page.getByTestId("unvalidated-notice")).toHaveText(UNVALIDATED_NOTE);
  if (phone) {
    await expect(page.getByTestId("discover-groups-trigger")).toContainText("Amphibians");
    await expect(
      page.getByTestId("discover-groups-trigger").getByTestId("group-unvalidated"),
    ).toHaveText("Unvalidated");
    await expectNoHorizontalOverflow(page);
  } else {
    await expect(groups.locator('[data-group="amphibian"]')).toHaveAttribute(
      "aria-current",
      "true",
    );
  }

  // Sound classes live under their own entry.
  const humanReq = asked(page, "/detections", { category: "human" });
  await pickGroup(page, phone, "Human sounds");
  await expect(page).toHaveURL(/[?&]group=human\b/);
  await humanReq;
  await expect(rows(page)).toHaveCount(ofHuman.length);
  await expect(rows(page).first()).toContainText("Human voice");
  await expect(page.getByTestId("unvalidated-notice")).toHaveText(UNVALIDATED_NOTE);

  // Benchmarked birds show no unvalidated notice.
  const birdsReq = asked(page, "/detections", { category: "bird" });
  await pickGroup(page, phone, "Birds");
  await expect(page).toHaveURL(/[?&]group=bird\b/);
  await birdsReq;
  await expect(rows(page)).toHaveCount(ofBirds.length);
  await expect(rows(page).first()).toContainText(ofBirds[0]?.common_name ?? "");
  await expect(page.getByTestId("unvalidated-notice")).toHaveCount(0);

  // An address with legacy group=birds still opens birds.
  const legacyBirds = asked(page, "/detections", { category: "bird" });
  await page.goto("/discover?range=season&group=birds");
  await legacyBirds;
  await expect(rows(page)).toHaveCount(ofBirds.length);
  if (phone) {
    await expect(page.getByTestId("discover-groups-trigger")).toContainText("Birds");
  } else {
    await expect(groups.locator('[data-group="bird"]')).toHaveAttribute("aria-current", "true");
  }

  // An unheard category named in the address is shown and selected with the empty state.
  const batsReq = asked(page, "/detections", { category: "bat" });
  await page.goto("/discover?range=season&group=bat");
  await batsReq;
  await expect(page.getByTestId("discover-none")).toHaveText(FILTERED_NONE);
  if (phone) {
    await expect(page.getByTestId("discover-groups-trigger")).toContainText("Bats");
  } else {
    await expect(groups.locator('[data-group="bat"]')).toHaveAttribute("aria-current", "true");
  }

  await page.getByRole("link", { name: "Reset filters" }).click();
  await expect(page).toHaveURL(/\/discover\?range=season$/);
  await expect(rows(page)).toHaveCount(animalSeason.length);
  if (!phone) {
    await expect(groups.locator('[data-group="bat"]')).toHaveCount(0);
  }
});

test("when /stats/categories is refused (422 mixed models), Discover still offers groups and notes the failure", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const ofBirds = season.filter((item) => categoryOf(item.species_id) === "bird");
  await playBack(page);
  await page.route("**/api/v1/stats/categories*", (route) =>
    route.fulfill({
      status: 422,
      contentType: "application/problem+json",
      body: JSON.stringify({
        type: "https://docs.silvasonic.de/api/problems#invalid_parameter",
        title: "Invalid parameter",
        status: 422,
        code: "invalid_parameter",
        detail:
          "These counts come from 2 models of birdnet (birdnet-2.4, birdnet-plus-3.0); they are not added up. Choose with model_id.",
      }),
    }),
  );

  await page.goto("/discover?range=season");
  const notice = page.getByTestId("discover-groups-fallback");
  await expect(notice).toBeVisible();
  await expect(notice).toHaveAttribute("role", "status");
  await expect(notice).toContainText(
    "The station refused the request for its groups; showing all groups without validation marks.",
  );
  await expect(notice.getByTestId("discover-groups-retry")).toHaveCount(0);
  await expect(notice.getByRole("button", { name: "Try again" })).toHaveCount(0);
  if (phone) {
    await expect(page.getByTestId("discover-groups")).toHaveAttribute("data-mode", "menu");
    await expectNoHorizontalOverflow(page);
  }

  const birdsReq = asked(page, "/detections", { category: "bird" });
  await pickGroup(page, phone, "Birds");
  await birdsReq;
  await expect(page).toHaveURL(/[?&]group=bird\b/);
  await expect(rows(page)).toHaveCount(ofBirds.length);

  await page.goto("/discover/species/hyla-arborea?range=season");
  await expect(page.getByTestId("discover-groups-fallback")).toBeVisible();
  await expect(page.getByTestId("discover-groups-retry")).toHaveCount(0);
});

test("a transient /stats/categories failure recovers on switching tab or time range", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  let fail = true;
  await playBack(page);
  await page.route("**/api/v1/stats/categories*", (route) => {
    if (!fail) return route.fallback();
    return route.fulfill({
      status: 500,
      contentType: "application/problem+json",
      body: JSON.stringify({
        type: "https://docs.silvasonic.de/api/problems#internal_error",
        title: "Internal Server Error",
        status: 500,
        code: "internal_error",
      }),
    });
  });

  await page.goto("/discover?range=season");
  await expect(page.getByTestId("discover-groups-fallback")).toBeVisible();
  await expect(page.getByTestId("discover-groups-retry")).toBeVisible();
  await expect(page.getByTestId("discover-groups-retry")).toHaveText("Try again");

  // Recovery when switching Discover tabs without leaving the Discover layout.
  fail = false;
  const byTab = asked(page, "/stats/categories", {});
  await page.getByTestId("discover-tabs").getByRole("link", { name: "Species" }).click();
  await byTab;
  await expect(page.getByTestId("discover-groups-fallback")).toHaveCount(0);
  if (phone) {
    await page.getByTestId("discover-groups-trigger").click();
    const menu = page.getByTestId("discover-groups-menu");
    await expect(menu.getByTestId("discover-groups-species").locator("[data-group]")).toHaveCount(
      4,
    );
    await expect(menu.locator('[data-group="bat"]')).toHaveCount(0);
    await page.keyboard.press("Escape");
  } else {
    const groups = page.getByTestId("discover-groups");
    await expect(groups.getByTestId("discover-groups-species").locator("[data-group]")).toHaveCount(
      4,
    );
    await expect(groups.locator('[data-group="bat"]')).toHaveCount(0);
  }

  // Recovery when changing the time range.
  fail = true;
  await page.goto("/discover?range=season");
  await expect(page.getByTestId("discover-groups-fallback")).toBeVisible();
  fail = false;
  const byRange = asked(page, "/stats/categories", {});
  if (phone) {
    await page.getByTestId("range-chip").click();
    await page.getByTestId("range-sheet").getByRole("radio", { name: "7 days" }).click();
  } else {
    await page.getByTestId("range-control").getByRole("radio", { name: "7 days" }).click();
  }
  await byRange;
  await expect(page.getByTestId("discover-groups-fallback")).toHaveCount(0);
});

test("the all-time groups are not asked for again on tab, range or visibility changes while fresh", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  let categoryRequests = 0;
  // Fixed clock so `lastOkAt` is pinned to `clock.now` without real-time drift.
  await playBack(page);
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === "/api/v1/stats/categories") categoryRequests += 1;
  });

  await page.goto("/discover?range=season");
  await expect(rows(page)).toHaveCount(animalSeason.length);
  expect(categoryRequests).toBe(1);

  // Two tab changes within five minutes make no additional request.
  const tabs = page.getByTestId("discover-tabs");
  await tabs.getByRole("link", { name: "Species" }).click();
  await expect(page.getByTestId("species-card").first()).toBeVisible();
  await tabs.getByRole("link", { name: "Statistics" }).click();
  await expect(page.getByTestId("statistics-detections")).toBeVisible();
  expect(categoryRequests).toBe(1);

  // A range change and returning to the tab also reuse the fresh answer.
  if (phone) {
    await page.getByTestId("range-chip").click();
    await page.getByTestId("range-sheet").getByRole("radio", { name: "7 days" }).click();
    await expect(page.getByTestId("range-sheet")).toHaveCount(0);
  } else {
    await page.getByTestId("range-control").getByRole("radio", { name: "7 days" }).click();
  }
  await expect(page).toHaveURL(/[?&]range=7d\b/);
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await tabs.getByRole("link", { name: "Detections" }).click();
  await expect(page.getByTestId("discover-none")).toBeVisible();
  expect(categoryRequests).toBe(1);

  // Still fresh one second before the five-minute window closes.
  await page.clock.setFixedTime(new Date(Date.parse(clock.now) + 5 * 60_000 - 1_000));
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  expect(categoryRequests).toBe(1);

  // Once five minutes pass on the faked clock, the next move asks again.
  await page.clock.setFixedTime(new Date(Date.parse(clock.now) + 5 * 60_000));
  const refreshed = asked(page, "/stats/categories", {});
  await tabs.getByRole("link", { name: "Species" }).click();
  await refreshed;
  expect(categoryRequests).toBe(2);
});

test("a species without a common name is shown once in italics, and its page notes an unvalidated group", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await playBack(page);
  await page.goto("/discover?range=season&group=insect");
  await expect(page.getByTestId("unvalidated-notice")).toHaveText(UNVALIDATED_NOTE);

  const row = rows(page).first();
  await expect(rows(page)).toHaveCount(1);
  const rowText = (await row.textContent()) ?? "";
  expect(rowText.split("Gryllus campestris")).toHaveLength(2);
  await expect(row.locator(".italic", { hasText: "Gryllus campestris" })).toBeVisible();

  await row.click();
  const details = page
    .getByTestId(phone ? "inspector-sheet" : "inspector")
    .getByTestId("detection-details");
  const heading = details.locator("h3");
  await expect(heading).toHaveText("Gryllus campestris");
  await expect(heading).toHaveClass(/\bitalic\b/);
  expect(((await details.textContent()) ?? "").split("Gryllus campestris")).toHaveLength(2);

  await page.goto("/discover/species/gryllus-campestris?range=season");
  const h1 = page.getByRole("heading", { level: 1 });
  await expect(h1).toHaveText("Gryllus campestris");
  await expect(h1).toHaveClass(/\bitalic\b/);
  await expect(page.getByTestId("species-scientific")).toHaveCount(0);
  await expect(page.getByTestId("unvalidated-notice")).toHaveText(UNVALIDATED_NOTE);

  // Sound classes share one name too, but are not Latin species names: upright, never italic.
  await page.goto("/discover/species/engine?range=season");
  const engineH1 = page.getByRole("heading", { level: 1 });
  await expect(engineH1).toHaveText("Engine");
  await expect(engineH1).not.toHaveClass(/\bitalic\b/);
  await expect(page.getByTestId("species-scientific")).toHaveCount(0);

  await page.goto("/discover?range=season&group=environment");
  const engineRow = rows(page).filter({ hasText: "Engine" }).first();
  await expect(engineRow).toBeVisible();
  await expect(engineRow.locator(".italic", { hasText: "Engine" })).toHaveCount(0);
});

test("an older link to one sound class opens under its group and shows its detections", async ({
  page,
}) => {
  const ofEngines = season.filter((item) => item.species_id === "engine");
  await playBack(page);
  await page.goto("/discover?range=season&species=engine");
  await expect(page).toHaveURL(/[?&]group=environment\b/);
  await expect(page).toHaveURL(/[?&]species=engine\b/);
  await expect(rows(page)).toHaveCount(ofEngines.length);
  await expect(rows(page).first()).toContainText("Engine");
  await expect(page.getByTestId("filter-species")).toHaveValue("engine");
  await expect(page.getByTestId("unvalidated-notice")).toHaveText(UNVALIDATED_NOTE);
});

test("the filters are in the address and in the request, and survive a reload", async ({
  page,
}) => {
  const microphone = animalSeason[0]?.microphone_id ?? "";
  const sure = animalSeason.filter((item) => item.confidence >= 0.7);
  const blackbirds = sure.filter((item) => item.species_id === "turdus-merula");
  await playBack(page);
  await page.goto("/discover?range=season");
  await expect(rows(page)).toHaveCount(animalSeason.length);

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

  request = asked(page, "/detections", { species_id: "turdus-merula", microphone_id: microphone });
  await page.getByTestId("filter-species").selectOption("turdus-merula");
  await request;
  await expect(rows(page)).toHaveCount(blackbirds.length);

  request = asked(page, "/detections", { species_id: "turdus-merula", sort: "started_at" });
  await page.getByTestId("filter-sort").selectOption("oldest");
  await request;

  await page.reload();
  await expect(page.getByTestId("filter-species")).toHaveValue("turdus-merula");
  await expect(page.getByTestId("filter-microphone")).toHaveValue(microphone);
  await expect(page.getByTestId("filter-confidence")).toHaveValue("0.7");
  await expect(page.getByTestId("filter-confidence-value")).toHaveText("70% and above");
  await expect(page.getByTestId("filter-sort")).toHaveValue("oldest");
  await expect(rows(page)).toHaveCount(blackbirds.length);

  // The order is no filter: resetting keeps it.
  await page.getByRole("link", { name: "Reset filters" }).click();
  await expect(page).toHaveURL(/\/discover\?range=season&sort=oldest$/);
  await expect(rows(page).first()).toContainText(animalSeason.at(-1)?.common_name ?? "");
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
  await expect(rows(page)).toHaveCount(animalSeason.length);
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
  await expect.poll(() => lists.length).toBeGreaterThan(before);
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
  await expect(rows(page)).toHaveCount(animalSeason.length);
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
  await expect(rows(page)).toHaveCount(
    animalSeason.filter((item) => item.confidence >= 0.8).length,
  );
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
  await expect(rows(page)).toHaveCount(animalSeason.length);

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

test.describe("translated sound classes (de-DE)", () => {
  test.use({ locale: "de-DE" });

  const baseDetection = season[0];
  if (!baseDetection) throw new Error("the recording holds no detection");
  const fireDetection: Schemas["Detection"] = {
    ...baseDetection,
    id: "01a2474d-2dff-7f46-9f1c-a94fdfad4901",
    species_id: "fire",
    scientific_name: "Fire",
    common_name: "Feuer",
  };
  const blackbirdDetection: Schemas["Detection"] = {
    ...baseDetection,
    id: "01a2474d-2dff-7f46-9f1c-a94fdfad4902",
    species_id: "turdus-merula",
    scientific_name: "Turdus merula",
    common_name: "Amsel",
  };
  const fireSpecies: Schemas["Species"] = {
    ...recorded.portrait,
    id: "fire",
    scientific_name: "Fire",
    common_name: "Feuer",
    common_names: { en: "Fire", de: "Feuer" },
    category: "environment",
  };
  const blackbirdSpecies: Schemas["Species"] = {
    ...recorded.portrait,
    id: "turdus-merula",
    scientific_name: "Turdus merula",
    common_name: "Amsel",
    common_names: { en: "Eurasian Blackbird", de: "Amsel" },
    category: "bird",
  };

  async function serveTranslated(page: Page): Promise<void> {
    await playBack(page, {
      "/species/fire": fireSpecies,
      "/species/turdus-merula": blackbirdSpecies,
    });
    await page.route("**/api/v1/detections?*", (route) =>
      route.fulfill({ json: { items: [fireDetection, blackbirdDetection], next_cursor: null } }),
    );
    await page.route(/\/api\/v1\/species\?/, (route) =>
      route.fulfill({ json: { items: [fireSpecies], next_cursor: null } }),
    );
  }

  async function fireItalics(page: Page, selector: string): Promise<string[]> {
    const texts = await page.locator(selector).allTextContents();
    return texts.map((text) => text.trim()).filter((text) => /Fire|Feuer/.test(text));
  }

  test("never italicizes the English label in details opened from Overview, while birds keep Latin italics", async ({
    page,
  }, testInfo) => {
    const phone = onPhone(testInfo.project.name);
    await serveTranslated(page);
    await page.goto("/?range=season");
    const latest = page.getByTestId("latest-detections");

    const fireLookup = page.waitForResponse(
      (res) => new URL(res.url()).pathname === "/api/v1/species/fire",
    );
    await latest.getByRole("button").filter({ hasText: "Feuer" }).click();
    const inspector = page.getByTestId(phone ? "inspector-sheet" : "inspector");
    const details = inspector.getByTestId("detection-details");
    await expect(details.locator("h3")).toHaveText("Feuer");
    await fireLookup;
    expect(await fireItalics(page, '[data-testid="detection-details"] .italic')).toEqual([]);
    await expect(details).not.toContainText("Fire");

    if (phone) {
      await inspector.getByRole("button", { name: "Schließen" }).click();
      await expect(inspector).toHaveCount(0);
    }

    await latest.getByRole("button").filter({ hasText: "Amsel" }).click();
    await expect(details.locator("h3")).toHaveText("Amsel");
    await expect(details.locator(".italic", { hasText: "Turdus merula" })).toBeVisible();
  });

  test("never italicizes the English label on Discover's detection list, species card or species page", async ({
    page,
  }) => {
    await serveTranslated(page);

    await page.goto("/discover?range=season&group=environment");
    await expect(rows(page).filter({ hasText: "Feuer" })).toBeVisible();
    expect(await fireItalics(page, '[data-testid="discover-detections"] .italic')).toEqual([]);

    await page.goto("/discover/species?range=season&group=environment");
    await expect(page.getByTestId("species-card").filter({ hasText: "Feuer" })).toBeVisible();
    expect(await fireItalics(page, '[data-testid="species-card"] .italic')).toEqual([]);

    await page.goto("/discover/species/fire?range=season");
    await expect(page.getByRole("heading", { level: 1, name: "Feuer" })).toBeVisible();
    await expect(page.getByTestId("species-scientific")).toHaveCount(0);
    expect(await fireItalics(page, "main .italic")).toEqual([]);
  });
});
