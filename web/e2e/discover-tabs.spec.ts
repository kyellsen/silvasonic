// Discover's tabs beside the list of detections: the species heard as cards
// and the statistics of the range, per animal group; from the recorded
// answers of a real station.
import { expect, test } from "@playwright/test";
import { asked, onPhone, playBack, recorded, type Schemas } from "./api.ts";

const number = new Intl.NumberFormat("en");
// The animal species of `SpeciesCategory`, as lib/labels.ts asks for them.
const ANIMALS = ["bird", "bat", "mammal", "amphibian", "reptile", "fish", "insect", "arachnid"];
const animals = recorded.species.season.items.filter((item) => ANIMALS.includes(item.category));
const sound = recorded.species.season.items.find((item) => !ANIMALS.includes(item.category));

/** Ten bands of a tenth each, as `GET /stats/detections/confidence` answers. */
const CONFIDENCE: Schemas["DetectionConfidence"] = {
  items: Array.from({ length: 10 }, (_, band) => ({
    confidence_from: band / 10,
    confidence_to: (band + 1) / 10,
    detection_count: band >= 6 ? 10 - band : 0,
  })),
};

test("a tab keeps the range and the group and leaves the other tabs' choices behind", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await playBack(page);
  await page.goto("/discover?range=season&group=birds&sort=oldest");
  const tabs = page.getByTestId("discover-tabs");
  await tabs.getByRole("link", { name: "Species" }).click();
  await expect(page).toHaveURL(/\/discover\/species\?range=season&group=bird$/);
  await expect(tabs.getByRole("link", { name: "Species" })).toHaveAttribute("aria-current", "page");
  await tabs.getByRole("link", { name: "Statistics" }).click();
  await expect(page).toHaveURL(/\/discover\/statistics\?range=season&group=bird$/);
  if (phone) {
    await expect(page.getByTestId("discover-groups-trigger")).toContainText("Birds");
  } else {
    await expect(
      page.getByTestId("discover-groups").getByRole("link", { name: "Birds" }),
    ).toHaveAttribute("aria-current", "true");
  }
});

test("the species heard in the range are cards, animal species only", async ({ page }) => {
  await playBack(page);
  const request = asked(page, "/species", {
    category: ANIMALS.join(","),
    sort: "-detection_count",
    limit: "48",
  });
  await page.goto("/discover/species?range=season");
  await request;
  const cards = page.getByTestId("species-card");
  await expect(cards).toHaveCount(animals.length);
  await expect(cards.first()).toContainText(animals[0]?.common_name ?? "");
  await expect(cards.first()).toContainText(
    `Detections: ${number.format(animals[0]?.stats?.detection_count ?? 0)}`,
  );
  if (sound) await expect(page.getByTestId("species-grid")).not.toContainText(sound.common_name);
  // The recording holds no pictures: every card shows its group's sign.
  await expect(page.getByTestId("species-picture-placeholder")).toHaveCount(animals.length);
  await expect(page.getByTestId("list-shown")).toContainText(`${animals.length}`);
  await cards.first().getByRole("link").click();
  await expect(page).toHaveURL(new RegExp(`/discover/species/${animals[0]?.id}\\?range=season$`));
});

test("species cards show distinct placeholder signs per group and italicize scientific names", async ({
  page,
}) => {
  await playBack(page);
  await page.goto("/discover/species?range=season");
  const cards = page.getByTestId("species-card");
  await expect(cards).toHaveCount(animals.length);

  // Bird and amphibian placeholder pictures use different category icons.
  const birdCard = cards.filter({ hasText: "Eurasian Blackbird" });
  const amphibianCard = cards.filter({ hasText: "European Tree Frog" });
  const birdIcon = await birdCard
    .getByTestId("species-picture-placeholder")
    .locator("svg")
    .getAttribute("class");
  const amphibianIcon = await amphibianCard
    .getByTestId("species-picture-placeholder")
    .locator("svg")
    .getAttribute("class");
  expect(birdIcon).toBeTruthy();
  expect(amphibianIcon).toBeTruthy();
  expect(birdIcon).not.toBe(amphibianIcon);

  // A species with both names keeps the common name upright and italicizes the scientific name.
  await expect(birdCard.getByRole("link", { name: "Eurasian Blackbird" })).not.toHaveClass(
    /\bitalic\b/,
  );
  await expect(birdCard.locator(".italic", { hasText: "Turdus merula" })).toBeVisible();

  // A biological species without a common name sets its scientific name once, in italics.
  const gryllusCard = cards.filter({ hasText: "Gryllus campestris" });
  await expect(gryllusCard.getByRole("link", { name: "Gryllus campestris" })).toHaveClass(
    /\bitalic\b/,
  );
  expect(((await gryllusCard.textContent()) ?? "").split("Gryllus campestris")).toHaveLength(2);

  // A sound class card stays upright rather than italicized as Latin.
  await page.goto("/discover/species?range=season&group=environment");
  const engineLink = page
    .getByTestId("species-card")
    .filter({ hasText: "Engine" })
    .getByRole("link", { name: "Engine" });
  await expect(engineLink).toBeVisible();
  await expect(engineLink).not.toHaveClass(/\bitalic\b/);
});

test("a search and the order narrow the cards on the station and stay in the address", async ({
  page,
}) => {
  await playBack(page);
  await page.goto("/discover/species?range=season");
  await expect(page.getByTestId("species-card")).toHaveCount(animals.length);

  const found = animals.filter((item) => item.common_name.toLowerCase().includes("black"));
  let request = asked(page, "/species", { q: "black" });
  await page.getByTestId("species-search").fill("black");
  await request;
  await expect(page).toHaveURL(/[?&]q=black\b/);
  await expect(page.getByTestId("species-card")).toHaveCount(found.length);

  request = asked(page, "/species", { q: "black", sort: "name" });
  await page.getByTestId("species-order").selectOption("name");
  await request;
  await expect(page).toHaveURL(/[?&]order=name\b/);
  const byName = found.map((item) => item.common_name).sort((a, b) => a.localeCompare(b, "en"));
  await expect(page.getByTestId("species-card").first()).toContainText(byName[0] ?? "");

  await page.reload();
  await expect(page.getByTestId("species-search")).toHaveValue("black");
  await expect(page.getByTestId("species-order")).toHaveValue("name");
  await expect(page.getByTestId("species-card")).toHaveCount(found.length);

  await page.getByTestId("species-search").fill("no such bird");
  await expect(page.getByTestId("species-none")).toHaveText(
    "No species in this range matches the search.",
  );
});

test("a picture the station cannot serve gives way to its group's sign", async ({ page }) => {
  const [first] = animals;
  if (!first) throw new Error("the recording holds no animal species");
  await playBack(page, {
    "/species": {
      items: [
        {
          ...first,
          // Not in the recording: the playback answers it 404.
          image_url: `/api/v1/species/${first.id}/image`,
          image_attribution: "A photographer, CC BY 4.0",
        },
      ],
      next_cursor: null,
    },
  });
  await page.goto("/discover/species?range=season");
  const card = page.getByTestId("species-card");
  await expect(card).toHaveCount(1);
  await expect(card.getByTestId("species-picture-placeholder")).toBeVisible();
  await expect(card.locator("img")).toHaveCount(0);
});

test("the statistics of the season: the numbers, the species and the charts", async ({ page }) => {
  await playBack(page, { "/stats/detections/confidence": CONFIDENCE });
  const confidence = asked(page, "/stats/detections/confidence", { category: ANIMALS.join(",") });
  const rarest = asked(page, "/species", { sort: "detection_count", limit: "10" });
  await page.goto("/discover/statistics?range=season");
  await confidence;
  await rarest;
  const summary = recorded.summary.season;
  await expect(page.getByTestId("statistics-detections")).toContainText(
    number.format(summary.detection_count),
  );
  await expect(page.getByTestId("statistics-species")).toContainText(
    number.format(summary.species_count),
  );
  const top = page.getByTestId("top-species").getByRole("listitem");
  await expect(top).toHaveCount(animals.length);
  await expect(top.first()).toContainText(animals[0]?.common_name ?? "");
  // Fewer species than the most heard list holds: the rarest repeat none of them.
  await expect(page.getByTestId("rarest-species-none")).toHaveText(
    "All species of this range are already among the most heard.",
  );
  // The timeline and the heat map open a period; the hours of the day and the
  // confidence are pictures that open nothing.
  const charts = page.getByRole("application");
  await expect(charts).toHaveCount(2);
  for (const name of [
    "Bar chart of detections by hour of day, summed over the range",
    "Bar chart of detections per tenth of confidence",
  ]) {
    await expect(page.getByRole("img", { name }).locator("svg path").first()).toBeAttached();
  }
  for (const index of [0, 1]) {
    await expect(charts.nth(index).locator("svg path").first()).toBeAttached();
  }
});

test("a bar opens with the group its counts are of, and another group closes it", async ({
  page,
}, testInfo) => {
  test.skip(onPhone(testInfo.project.name), "keys belong to the wide shell");
  await playBack(page);
  await page.goto("/discover/statistics?range=season&group=birds");
  await expect(page.getByTestId("unvalidated-notice")).toHaveCount(0);
  const timeline = page.getByRole("application").first();
  await expect(timeline.locator("svg path").first()).toBeAttached();
  await timeline.focus();
  await page.keyboard.press("End");
  await page.keyboard.press("Enter");
  const period = page.getByTestId("inspector").getByTestId("period-details");
  await expect(period).toBeVisible();
  await expect(period).toContainText("Group");
  await expect(period).not.toContainText("Animal group");
  await expect(period).toContainText("Birds");
  await page.getByTestId("discover-groups").getByRole("link", { name: "Amphibians" }).click();
  await expect(page).toHaveURL(/[?&]group=amphibian\b/);
  await expect(page.getByTestId("inspector-empty")).toBeVisible();
  await expect(page.getByTestId("unvalidated-notice")).toHaveText(
    "No accuracy is published for this group; treat a detection as a hint.",
  );
});

test("an unvalidated group shows the notice above its species cards too", async ({ page }) => {
  await playBack(page);
  await page.goto("/discover/species?range=season&group=amphibian");
  await expect(page.getByTestId("unvalidated-notice")).toHaveText(
    "No accuracy is published for this group; treat a detection as a hint.",
  );
  await expect(page.getByTestId("species-card")).toHaveCount(1);
  await expect(page.getByTestId("species-card").first()).toContainText("European Tree Frog");
});

test("a sound-class group's statistics do not show a species count of 0 beside a filled list", async ({
  page,
}) => {
  await playBack(page);
  await page.goto("/discover/statistics?range=season&group=environment");
  await expect(page.getByTestId("unvalidated-notice")).toHaveText(
    "No accuracy is published for this group; treat a detection as a hint.",
  );
  await expect(page.getByTestId("statistics-detections")).toContainText("9");
  await expect(page.getByTestId("top-species").getByRole("listitem")).toHaveCount(1);
  await expect(page.getByTestId("top-species")).toContainText("Engine");
  await expect(page.getByTestId("statistics-species")).toHaveCount(0);
});
