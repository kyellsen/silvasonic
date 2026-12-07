// The species' pictures in the lists: the most heard species on the
// Overview, the latest detections there and the detections of Discover. A
// species the station has a picture of shows it; one without, or one whose
// picture does not load, shows a quiet placeholder in the same frame, never a
// broken image. The recording holds no pictures, so the tests serve them.
import { expect, type Locator, type Page, test } from "@playwright/test";
import { PICTURE, playBack, recorded, type Schemas } from "./api.ts";

const ANIMALS = ["bird", "bat", "mammal", "amphibian", "reptile", "fish", "insect", "arachnid"];
const season = recorded.species.season.items.filter((item) => ANIMALS.includes(item.category));
const detections = recorded.detections.season.items;

function pictureOf(id: string): string {
  return `/species/${id}/image`;
}

/** Whether a row shows a picture that has loaded, not a broken one. */
async function loaded(row: Locator): Promise<boolean> {
  const image = row.getByTestId("species-picture").locator("img");
  if ((await image.count()) === 0) return false;
  return image.evaluate((element) => {
    const picture = element as HTMLImageElement;
    return picture.complete && picture.naturalWidth > 0;
  });
}

/** Counts the requests for each species' picture. */
function countPictures(page: Page): Map<string, number> {
  const counts = new Map<string, number>();
  page.on("request", (request) => {
    const found = /\/api\/v1\/species\/([^/]+)\/image$/.exec(new URL(request.url()).pathname);
    if (found?.[1]) counts.set(found[1], (counts.get(found[1]) ?? 0) + 1);
  });
  return counts;
}

test("the most heard species show their pictures, the others a placeholder", async ({ page }) => {
  const [first, second, ...rest] = season;
  if (!first || !second) throw new Error("the recording holds fewer than two animal species");
  const items: Schemas["Species"][] = [
    { ...first, image_url: `/api/v1${pictureOf(first.id)}`, image_attribution: "A, CC BY 4.0" },
    // Named, but the station cannot serve it: the playback answers 404.
    { ...second, image_url: `/api/v1${pictureOf(second.id)}`, image_attribution: "B, CC BY 4.0" },
    ...rest.map((item) => ({ ...item, image_url: null })),
  ];
  await playBack(page, {
    "/species": { items, next_cursor: null },
    [pictureOf(first.id)]: PICTURE,
  });
  await page.goto("/?range=season");
  const rows = page.getByTestId("top-species").getByRole("listitem");
  await expect(rows).toHaveCount(items.length);

  await expect.poll(() => loaded(rows.nth(0))).toBe(true);
  await expect(rows.nth(1).getByTestId("species-picture-placeholder")).toBeVisible();
  await expect(rows.nth(1).locator("img")).toHaveCount(0);
  for (const index of rest.keys()) {
    await expect(rows.nth(index + 2).getByTestId("species-picture-placeholder")).toBeVisible();
  }
  // The frame has its size before any picture arrives: every row the same.
  const sizes = await page
    .getByTestId("top-species")
    .getByTestId("species-picture")
    .evaluateAll((frames) => frames.map((frame) => frame.getBoundingClientRect().height));
  expect(new Set(sizes).size).toBe(1);
  // The picture is part of the row's link to the species' page: a tap where
  // it is shown reaches the link that covers the row.
  const picture = rows.nth(0).getByTestId("species-picture");
  await picture.scrollIntoViewIfNeeded();
  const box = await picture.boundingBox();
  if (!box) throw new Error("the picture has no box");
  await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
  await expect(page).toHaveURL(new RegExp(`/discover/species/${first.id}`));
});

test("the latest detections show their species' pictures", async ({ page }) => {
  const owl = detections.find((item) => item.species_id === "bubo-bubo");
  if (!owl) throw new Error("the recording holds no detection of bubo-bubo");
  const asked = countPictures(page);
  await playBack(page, { [pictureOf(owl.species_id)]: PICTURE });
  await page.goto("/?range=season");
  const rows = page.getByTestId("latest-detections").getByRole("button");
  await expect(rows).toHaveCount(detections.length);

  for (const [index, detection] of detections.entries()) {
    const row = rows.nth(index);
    if (detection.species_id === owl.species_id) {
      await expect.poll(() => loaded(row)).toBe(true);
    } else {
      // No picture on the station: the initial of the name, not a broken image.
      const placeholder = row.getByTestId("species-picture-placeholder");
      await expect(placeholder).toBeVisible();
      await expect(placeholder).toHaveText(detection.common_name.charAt(0).toUpperCase());
    }
  }
  // A picture that is missing is asked for once, not once per row.
  expect(asked.get("engine")).toBe(1);
  expect(asked.get("human-non-vocal")).toBe(1);
});

test("the detections of Discover show their species' pictures", async ({ page }) => {
  await playBack(page, { [pictureOf("bubo-bubo")]: PICTURE });
  await page.goto("/discover?range=season");
  const rows = page.getByTestId("discover-detections").getByRole("button");
  await expect(rows).toHaveCount(detections.length);
  const owl = rows.filter({ hasText: "Eurasian Eagle-Owl" });
  await expect.poll(() => loaded(owl)).toBe(true);
  const engine = rows.filter({ hasText: "Engine" }).first();
  await expect(engine.getByTestId("species-picture-placeholder")).toHaveText("E");
  await expect(engine.locator("img")).toHaveCount(0);
});

test("a station without any picture shows placeholders everywhere", async ({ page }) => {
  await playBack(page);
  await page.goto("/?range=season");
  await expect(page.getByTestId("top-species").getByRole("listitem")).toHaveCount(season.length);
  await expect(page.getByTestId("latest-detections").getByRole("button")).toHaveCount(
    detections.length,
  );
  await expect(page.getByTestId("species-picture-placeholder")).toHaveCount(
    season.length + detections.length,
  );
  await expect(page.locator('[data-testid="species-picture"] img')).toHaveCount(0);
});

test("a species' own detections show no picture beside its own", async ({ page }) => {
  const portrait = recorded.portrait;
  const [first] = detections;
  if (!first) throw new Error("the recording holds no detection");
  await playBack(page, {
    "/detections": {
      items: [{ ...first, species_id: portrait.id, common_name: portrait.common_name }],
      next_cursor: null,
    },
  });
  await page.goto(`/discover/species/${portrait.id}?range=season`);
  const row = page.locator(`button[data-detection="${first.id}"]`);
  await expect(row).toBeVisible();
  await expect(row.getByTestId("species-picture")).toHaveCount(0);
});
