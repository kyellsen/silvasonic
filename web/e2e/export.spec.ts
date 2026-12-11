// Discover › Export: a link per file format that downloads the detections of
// the range with the filters of the list (`GET /detections/export`), names in
// the app's language, and the note that the station refuses a very large
// selection. A link cannot show why a download was refused, so the note
// says it beforehand. The file name from Content-Disposition is the smoke
// test's to check: the browser downloads past Playwright's routes.
import { expect, test } from "@playwright/test";
import { clock, playBack, recorded, type Schemas } from "./api.ts";

const SPECIES = "turdus-merula";
const MICROPHONE = recorded.microphones.items[0]?.id ?? "";
const RECORDING = recorded.recordings.today.items.find((item) =>
  recorded.detections.today.items.some((detection) => detection.recording_id === item.id),
) as Schemas["Recording"];
const RECORDING_DETECTION = recorded.detections.today.items.find(
  (detection) => detection.recording_id === RECORDING?.id,
) as Schemas["Detection"];

const VIEWER_SESSION: Schemas["Session"] = {
  id: "00000000-0000-4000-8000-000000000102",
  user: {
    id: "00000000-0000-4000-8000-000000000012",
    username: "viewer",
    display_name: "Station Viewer",
    role: "viewer",
    active: true,
    language: "en",
    totp_enabled: false,
    created_at: "2026-12-02T10:00:00Z",
    last_login_at: null,
  },
  auth_method: "password",
  created_at: "2026-12-09T09:00:00Z",
  last_used_at: "2026-12-09T11:30:00Z",
  expires_at: "2026-12-23T09:00:00Z",
  current: true,
  client: { user_agent: "Test Browser", ip: "198.51.100.11" },
};

function filterParams(url: URL, omit: readonly string[]): Record<string, string> {
  const result: Record<string, string> = {};
  for (const [key, value] of url.searchParams) {
    if (!omit.includes(key)) result[key] = value;
  }
  return result;
}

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

test("species page export matches its detections list query apart from paging", async ({
  page,
}) => {
  const portrait = recorded.portrait;
  await playBack(page);
  const listRequest = page.waitForRequest(
    (request) => new URL(request.url()).pathname === "/api/v1/detections",
  );
  await page.goto(`/discover/species/${portrait.id}?range=season`);
  const listUrl = new URL((await listRequest).url());

  await page.getByTestId("species-export").click();
  const csv = page.getByTestId("species-export-csv");
  const ndjson = page.getByTestId("species-export-ndjson");
  await expect(csv).toHaveAttribute("download", "");
  await expect(ndjson).toHaveAttribute("download", "");
  await expect(csv).toHaveAccessibleDescription(
    "The station refuses a very large selection; then narrow the range or the filters.",
  );

  const ndjsonHref = await ndjson.getAttribute("href");
  expect(ndjsonHref).not.toBeNull();
  const ndjsonUrl = new URL(ndjsonHref ?? "", "http://localhost");
  expect(ndjsonUrl.pathname).toBe("/api/v1/detections/export");
  expect(ndjsonUrl.searchParams.get("format")).toBe("ndjson");
  expect(filterParams(ndjsonUrl, ["format", "lang"])).toEqual(
    filterParams(listUrl, ["sort", "limit", "cursor"]),
  );

  const download = page.waitForEvent("download");
  await csv.click();
  const exportUrl = new URL((await download).url());
  expect(exportUrl.pathname).toBe("/api/v1/detections/export");
  expect(exportUrl.searchParams.get("format")).toBe("csv");
  expect(exportUrl.searchParams.get("lang")).toBe("en");
  expect(filterParams(exportUrl, ["format", "lang"])).toEqual(
    filterParams(listUrl, ["sort", "limit", "cursor"]),
  );
  expect(filterParams(exportUrl, ["format", "lang"])).toEqual({
    from: clock.ranges.season.from,
    to: clock.ranges.season.to,
    species_id: portrait.id,
  });
});

test("recording page export matches its detections list query apart from paging", async ({
  page,
}) => {
  await playBack(page, {
    [`/recordings/${RECORDING.id}`]: RECORDING,
    "/detections": { items: [RECORDING_DETECTION], next_cursor: null },
  });
  await page.route(`**/api/v1/recordings/${RECORDING.id}/audio*`, async (route) => {
    await route.fulfill({
      status: 410,
      contentType: "application/problem+json",
      body: JSON.stringify({ title: "Gone", status: 410, code: "media_unavailable" }),
    });
  });
  const listRequest = page.waitForRequest(
    (request) => new URL(request.url()).pathname === "/api/v1/detections",
  );
  await page.goto(`/timeline/recordings/${RECORDING.id}`);
  const listUrl = new URL((await listRequest).url());

  await page.getByTestId("recording-export").click();
  const csv = page.getByTestId("recording-export-csv");
  const ndjson = page.getByTestId("recording-export-ndjson");
  await expect(csv).toHaveAttribute("download", "");
  await expect(ndjson).toHaveAttribute("download", "");
  await expect(csv).toHaveAccessibleDescription(
    "The station refuses a very large selection; then narrow the range or the filters.",
  );

  const ndjsonHref = await ndjson.getAttribute("href");
  expect(ndjsonHref).not.toBeNull();
  const ndjsonUrl = new URL(ndjsonHref ?? "", "http://localhost");
  expect(ndjsonUrl.pathname).toBe("/api/v1/detections/export");
  expect(ndjsonUrl.searchParams.get("format")).toBe("ndjson");
  expect(filterParams(ndjsonUrl, ["format", "lang"])).toEqual(
    filterParams(listUrl, ["sort", "limit", "cursor"]),
  );

  const download = page.waitForEvent("download");
  await csv.click();
  const exportUrl = new URL((await download).url());
  expect(exportUrl.pathname).toBe("/api/v1/detections/export");
  expect(exportUrl.searchParams.get("format")).toBe("csv");
  expect(exportUrl.searchParams.get("lang")).toBe("en");
  expect(filterParams(exportUrl, ["format", "lang"])).toEqual(
    filterParams(listUrl, ["sort", "limit", "cursor"]),
  );
  expect(filterParams(exportUrl, ["format", "lang"])).toEqual({
    recording_id: RECORDING.id,
  });
});

test("a signed-in viewer on a read-only station may export on species and recording pages", async ({
  page,
}) => {
  await playBack(page, {
    "/info": {
      ...recorded.info,
      setup_required: false,
      auth_methods: ["password"],
      writes_enabled: false,
    },
    "/auth/session": VIEWER_SESSION,
    [`/recordings/${RECORDING.id}`]: RECORDING,
    "/detections": { items: [RECORDING_DETECTION], next_cursor: null },
  });
  await page.route(`**/api/v1/recordings/${RECORDING.id}/audio*`, async (route) => {
    await route.fulfill({
      status: 410,
      contentType: "application/problem+json",
      body: JSON.stringify({ title: "Gone", status: 410, code: "media_unavailable" }),
    });
  });

  await page.goto(`/discover/species/${recorded.portrait.id}?range=season`);
  await page.getByTestId("species-export").click();
  const speciesDownload = page.waitForEvent("download");
  await page.getByTestId("species-export-csv").click();
  expect(new URL((await speciesDownload).url()).searchParams.get("species_id")).toBe(
    recorded.portrait.id,
  );

  await page.goto(`/timeline/recordings/${RECORDING.id}`);
  await page.getByTestId("recording-export").click();
  const recordingDownload = page.waitForEvent("download");
  await page.getByTestId("recording-export-ndjson").click();
  expect(new URL((await recordingDownload).url()).searchParams.get("recording_id")).toBe(
    RECORDING.id,
  );
});
