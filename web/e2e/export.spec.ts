// Discover › Export: a link per file format that downloads the detections of
// the range with the filters of the list (`GET /detections/export`), names in
// the app's language, and the note that the station refuses a very large
// selection. A link cannot show why a download was refused, so the note
// says it beforehand. The file name from Content-Disposition is the smoke
// test's to check: the browser downloads past Playwright's routes.
import { expect, test } from "@playwright/test";
import { clock, playBack, recorded } from "./api.ts";

const SPECIES = "turdus-merula";
const MICROPHONE = recorded.microphones.items[0]?.id ?? "";

test("the menu downloads the detections of the list with the page's filters", async ({ page }) => {
  await playBack(page);
  await page.goto(
    `/discover?range=season&group=birds&species=${SPECIES}&microphone=${MICROPHONE}&confidence=0.7&sort=oldest`,
  );
  await page.getByTestId("discover-export").click();
  const csv = page.getByTestId("discover-export-csv");
  // An empty attribute: the file is named by the station's Content-Disposition,
  // never by a word of the app's own.
  await expect(csv).toHaveAttribute("download", "");
  // The browser downloads past the page's routes, so the test reads the URL
  // the download was started with, not an answer.
  const download = page.waitForEvent("download");
  await csv.click();
  const asked = new URL((await download).url());
  expect(asked.pathname).toBe("/api/v1/detections/export");
  expect(Object.fromEntries(asked.searchParams)).toEqual({
    format: "csv",
    lang: "en",
    from: clock.ranges.season.from,
    to: clock.ranges.season.to,
    category: "bird",
    species_id: SPECIES,
    microphone_id: MICROPHONE,
    min_confidence: "0.7",
    review_state: "unreviewed,confirmed",
  });
});

test("each format is a link of its own, and the limit is said beforehand", async ({ page }) => {
  await playBack(page);
  await page.goto("/discover?range=season");
  await page.getByTestId("discover-export").click();
  const csv = page.getByTestId("discover-export-csv");
  const ndjson = page.getByTestId("discover-export-ndjson");
  await expect(csv).toHaveAttribute("href", /\/api\/v1\/detections\/export\?format=csv&lang=en&/);
  await expect(ndjson).toHaveAttribute("href", /\/api\/v1\/detections\/export\?format=ndjson&/);
  // At "all", export asks for animal species categories only, never sound classes.
  const csvHref = await csv.getAttribute("href");
  expect(csvHref).not.toBeNull();
  expect(new URL(csvHref ?? "", "http://localhost").searchParams.get("category")).toBe(
    "bird,bat,mammal,amphibian,reptile,fish,insect,arachnid",
  );
  await expect(csv).toHaveAccessibleDescription(
    "The station refuses a very large selection; then narrow the range or the filters.",
  );
});
