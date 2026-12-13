// The Overview: the numbers of the range, the latest detections, the most
// heard species, the timeline and the heat map, from the recorded answers of
// a real station; and an empty state for what the API does not serve yet.
import { expect, type Locator, type Page, test } from "@playwright/test";
import { asked, onPhone, playBack, recorded } from "./api.ts";
import {
  gw1AnalysisLaggingAlerts,
  gw1AnalysisModules,
  gw1AnalysisStalledAlerts,
  reported,
} from "./reported.ts";

const number = new Intl.NumberFormat("en");
// The animal species of `SpeciesCategory`, as lib/labels.ts asks for them.
const ANIMALS = ["bird", "bat", "mammal", "amphibian", "reptile", "fish", "insect", "arachnid"];

/** The animal species of a recorded page; sound classes are not species. */
function animals(page: { items: { category: string; common_name: string }[] }) {
  return page.items.filter((item) => ANIMALS.includes(item.category));
}
const NO_DETECTIONS = "No detections in this range.";

function details(page: Page, phone: boolean): Locator {
  return page.getByTestId(phone ? "inspector-sheet" : "inspector");
}

test("today's numbers are the ones the API reports", async ({ page }) => {
  await playBack(page);
  // Detections and species are asked for of animal species only.
  const numbers = asked(page, "/stats/summary", { category: ANIMALS.join(",") });
  await page.goto("/");
  await numbers;
  const summary = recorded.summary.today;
  await expect(page.getByTestId("tile-detections")).toContainText(
    number.format(summary.detection_count),
  );
  await expect(page.getByTestId("tile-species")).toContainText(
    number.format(summary.species_count),
  );
  await expect(page.getByTestId("tile-recorded")).toContainText(
    `Recordings: ${number.format(summary.recording_count)}`,
  );
  const latest = recorded.detections.today.items;
  await expect(page.getByTestId("latest-detections").getByRole("button")).toHaveCount(
    latest.length,
  );
  await expect(page.getByTestId("latest-detections")).toContainText(latest[0]?.common_name ?? "");
});

test("the season shows its detections, species in order and both charts", async ({ page }) => {
  await playBack(page);
  await page.goto("/?range=season");
  const summary = recorded.summary.season;
  await expect(page.getByTestId("tile-detections")).toContainText(
    number.format(summary.detection_count),
  );
  await expect(page.getByTestId("tile-recorded")).toContainText(
    `Recordings: ${number.format(summary.recording_count)}`,
  );
  await expect(page.getByTestId("latest-detections").getByRole("button")).toHaveCount(
    recorded.detections.season.items.length,
  );
  const season = animals(recorded.species.season);
  const names = season.map((species) => species.common_name);
  const rows = page.getByTestId("top-species").getByRole("listitem");
  await expect(rows).toHaveCount(names.length);
  for (const [index, name] of names.entries()) {
    await expect(rows.nth(index)).toContainText(name);
  }
  // Sound classes, such as an engine, are not listed as species.
  const sound = recorded.species.season.items.find((item) => !ANIMALS.includes(item.category));
  if (sound) await expect(page.getByTestId("top-species")).not.toContainText(sound.common_name);
  // Both charts are drawn: an SVG with marks inside each chart region.
  const charts = page.getByRole("application");
  await expect(charts).toHaveCount(2);
  await expect(charts.nth(0).locator("svg path").first()).toBeAttached();
  await expect(charts.nth(1).locator("svg path").first()).toBeAttached();
});

test("a busy database is a calm notice, and the numbers follow by themselves", async ({ page }) => {
  await playBack(page);
  let busy = true;
  await page.route("**/api/v1/stats/summary?*", (route) => {
    if (!busy) return route.fallback();
    return route.fulfill({
      status: 503,
      contentType: "application/problem+json",
      headers: { "Retry-After": "1" },
      body: JSON.stringify({ title: "Service Unavailable", status: 503, code: "database_busy" }),
    });
  });
  await page.goto("/");
  const tile = page.getByTestId("tile-detections");
  await expect(tile.getByTestId("query-busy")).toHaveText(
    "The station is busy for a moment. The page asks again by itself.",
  );
  await expect(tile.getByRole("alert")).toHaveCount(0);
  busy = false;
  await expect(tile).toContainText(number.format(recorded.summary.today.detection_count));
  await expect(tile.getByTestId("query-busy")).toHaveCount(0);
});

test("what the API does not serve yet is an empty state, not an error", async ({ page }) => {
  await playBack(page);
  await page.goto("/");
  for (const [testid, title] of [
    ["tile-recording", "Live status is not reported yet"],
    ["tile-upload", "Upload state is not reported yet"],
    ["coverage", "Recording gaps are not reported yet"],
  ] as const) {
    const state = page.getByTestId(testid).locator('[data-state="unavailable"]');
    await expect(state).toBeVisible();
    await expect(state).toContainText(title);
  }
  // Storage is served: the tile next to them holds a number.
  await expect(page.getByTestId("tile-storage")).toContainText("%");
  await expect(page.getByRole("alert")).toHaveCount(0);
});

test("the cards fill in as soon as the operations answer", async ({ page }) => {
  await playBack(page, reported);
  await page.goto("/");
  await expect(page.getByTestId("tile-recording")).toContainText("1 of 2");
  await expect(page.getByTestId("tile-upload")).toContainText("12");
  await expect(page.getByTestId("tile-upload")).toContainText("In the queue");
  // 5,400 of 6,600 seconds recorded, three gaps.
  await expect(page.getByTestId("coverage")).toContainText("81.8%");
  await expect(page.getByTestId("coverage")).toContainText("Gaps: 3");
  await expect(page.locator('[data-state="unavailable"]')).toHaveCount(0);
});

test("a station that stops answering is nowhere shown recording in green", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const status = reported["/station/status"];
  const microphones = reported["/microphones"];
  await playBack(
    page,
    {
      ...reported,
      "/station/status": {
        ...status,
        state: "ok",
        recording: { ...status.recording, recording_count: 2, expected_count: 2 },
      },
      "/microphones": {
        ...microphones,
        items: microphones.items.map((microphone) => ({
          ...microphone,
          recording: { ...microphone.recording, state: "recording" },
        })),
      },
    },
    { ticking: true },
  );
  await page.goto("/");
  const head = page.getByRole(phone ? "link" : "button", { name: /^Station: .+, recording$/ });
  await expect(head.locator("[data-tone]")).toHaveAttribute("data-tone", "success");
  await expect(page.getByTestId("tile-recording-label")).toHaveText("Microphones recording");

  // From now on the station answers nothing.
  await page.route("**/api/v1/**", (route) => route.abort());
  await page.clock.runFor(30_000);
  const tile = page.getByTestId("tile-recording");
  await expect(tile.getByTestId("query-stale")).toHaveText(
    /^\s*As of 07:50\sPM · The station does not answer\. The page tries again by itself\.$/,
  );
  await expect(tile).toContainText("2 of 2");
  await expect(page.getByTestId("tile-recording-label")).toHaveText(
    "Last reported: Microphones recording",
  );
  const stale = page.getByRole(phone ? "link" : "button", { name: /^Station: .+, not current$/ });
  await expect(stale.locator("[data-tone]")).toHaveAttribute("data-tone", "unknown");
  await expect(page.locator('[data-tone="success"]')).toHaveCount(0);
  if (!phone) {
    await stale.click();
    await expect(page.getByRole("menuitem").first()).toContainText(
      "Last reported: 2 of 2 microphones · not current",
    );
    await page.keyboard.press("Escape");
  }

  // The microphone cards say the same.
  const nav = phone ? page.getByTestId("tab-bar") : page.getByTestId("menu");
  await nav.getByRole("link", { name: "Station" }).click();
  await expect(page).toHaveURL(/\/station\b/);
  const cards = page.getByTestId("microphone-card");
  await expect(cards).toHaveCount(microphones.items.length);
  for (const card of await cards.all()) {
    await expect(card).toContainText("Last reported: Recording");
    await expect(card.locator("[data-tone]")).toHaveAttribute("data-tone", "unknown");
  }
  await expect(page.getByTestId("query-stale")).toHaveCount(1);
  await expect(page.locator('[data-tone="success"]')).toHaveCount(0);
});

test("a status read that hangs is given up by the next tick, and the status shown as old", async ({
  page,
}) => {
  let hang = false;
  await playBack(page, reported, { ticking: true });
  await page.route(
    (url) => url.pathname === "/api/v1/station/status",
    async (route) => {
      // An answer that never comes, as from a station gone behind a half-open connection.
      if (hang) return;
      await route.fallback();
    },
  );
  await page.goto("/");
  const tile = page.getByTestId("tile-recording");
  await expect(tile).toContainText("1 of 2");
  hang = true;
  await page.clock.runFor(30_000);
  // The read under way: nothing is old yet.
  await expect(tile.getByTestId("query-stale")).toHaveCount(0);
  await page.clock.runFor(30_000);
  await expect(tile.getByTestId("query-stale")).toHaveText(
    /^\s*As of 07:50\sPM · The station does not answer\./,
  );
  await expect(page.getByTestId("tile-recording-label")).toHaveText(
    "Last reported: Microphones recording",
  );
});

test("a detection opens in the details and closes again", async ({ page }, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await playBack(page);
  await page.goto("/?range=season");
  const first = recorded.detections.season.items[0];
  const row = page.getByTestId("latest-detections").getByRole("button").first();
  await row.click();
  const shown = details(page, phone).getByTestId("detection-details");
  await expect(shown).toBeVisible();
  await expect(shown).toContainText(first?.common_name ?? "");
  await expect(shown).toContainText(first?.scientific_name ?? "");
  if (phone) {
    await page.getByTestId("inspector-sheet").getByRole("button", { name: "Close" }).click();
    await expect(page.getByTestId("inspector-sheet")).toHaveCount(0);
  } else {
    await expect(row).toHaveAttribute("aria-pressed", "true");
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("inspector-empty")).toBeVisible();
  }
});

test("a clip the station does not deliver is named as missing, and only that clip", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await playBack(page);
  await page.goto("/?range=season");
  const latest = page.getByTestId("latest-detections").getByRole("button");
  await latest.first().click();
  const shown = details(page, phone).getByTestId("detection-details");
  await shown.getByRole("button", { name: "Play clip" }).click();
  await expect(shown.locator('[data-state="unavailable"]')).toBeVisible();
  await expect(shown).toContainText("Clip not available");
  // Another detection's clip is offered as usual.
  if (phone)
    await page.getByTestId("inspector-sheet").getByRole("button", { name: "Close" }).click();
  await latest.nth(1).click();
  await expect(shown.getByRole("button", { name: "Play clip" })).toBeVisible();
});

test("a new language renames the open detection and the clip in the bar", async ({
  page,
}, testInfo) => {
  test.skip(
    onPhone(testInfo.project.name),
    "on the phone the language is set on another page, and leaving a page closes the details",
  );
  const first = recorded.detections.season.items[0];
  if (!first) throw new Error("the recording holds no detection");
  const german = "Name auf Deutsch";
  await playBack(page);
  // The station once it has German names: this detection, asked for in German.
  await page.route(`**/api/v1/detections/${first.id}`, async (route) => {
    const language = route.request().headers()["accept-language"] ?? "";
    const common_name = language.startsWith("de") ? german : first.common_name;
    await route.fulfill({ json: { ...first, common_name } });
  });
  await page.goto("/?range=season");
  await page.getByTestId("latest-detections").getByRole("button").first().click();
  const shown = page.getByTestId("inspector").getByTestId("detection-details");
  await shown.getByRole("button", { name: "Play clip" }).click();
  const bar = page.getByTestId("player-bar");
  await expect(bar).toContainText(first.common_name);
  await page.getByRole("button", { name: "Language: English" }).click();
  await page.getByRole("menuitemradio", { name: "Deutsch" }).click();
  await expect(shown).toContainText(german);
  await expect(bar).toContainText(german);
});

test("a bar of the timeline is reached by key and becomes the range", async ({
  page,
}, testInfo) => {
  test.skip(onPhone(testInfo.project.name), "keys belong to the wide shell");
  await playBack(page);
  await page.goto("/");
  const timeline = page.getByRole("application").first();
  await expect(timeline.locator("svg path").first()).toBeAttached();
  await timeline.focus();
  await page.keyboard.press("End");
  await page.keyboard.press("Enter");
  const period = page.getByTestId("inspector").getByTestId("period-details");
  await expect(period).toBeVisible();
  await period.getByRole("button", { name: "Set as range" }).click();
  // The last hour of the day in Europe/Berlin, as local time in the address.
  await expect(page).toHaveURL(/from=2026-12-05T23%3A00&to=2026-12-06T00%3A00/);
});

test("a range with nothing in it says so", async ({ page }) => {
  await playBack(page);
  await page.goto("/?range=7d");
  await expect(page.getByTestId("tile-detections")).toContainText("0");
  await expect(page.getByRole("main")).toContainText(NO_DETECTIONS);
  await expect(page.getByTestId("latest-detections")).toHaveCount(0);
});

test("an unreachable station is told once, with the page still there", async ({ page }) => {
  await page.clock.setFixedTime(new Date("2026-12-05T18:50:00Z"));
  await page.route("**/api/v1/**", (route) => route.abort("connectionrefused"));
  await page.goto("/");
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  await expect(page.getByTestId("overview-unreachable")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(1);
  await expect(page.getByTestId("tile-detections")).toHaveCount(0);
});

test("a station without a time zone is shown in the device's, and the page says so", async ({
  page,
}) => {
  // The recorded station has no time zone set; the browser is in Berlin.
  expect(recorded.station.timezone).toBeNull();
  await playBack(page);
  await page.goto("/");
  await expect(page.getByTestId("zone-note")).toHaveText(
    "The station has no time zone set; times are in this device's time zone (Europe/Berlin).",
  );
});

test("a station with a time zone is shown and bucketed in it, wherever it is read", async ({
  page,
}) => {
  await playBack(page, { "/station": { ...recorded.station, timezone: "America/New_York" } });
  const bucketed = page.waitForRequest(
    (request) =>
      request.url().includes("/api/v1/stats/detections/heatmap") &&
      new URL(request.url()).searchParams.get("timezone") === "America/New_York",
  );
  await page.goto("/");
  await bucketed;
  await expect(page.getByTestId("zone-note")).toHaveText(
    "Times are in the station's time zone (America/New_York).",
  );
});

test("an upload that is switched off shows its state, not a queue", async ({ page }) => {
  await playBack(page, {
    ...reported,
    "/sync": {
      enabled: false,
      configured: false,
      target_state: "off",
      state: "disabled",
      pending_count: null,
    },
  });
  await page.goto("/");
  await expect(page.getByTestId("tile-upload")).toContainText("Switched off");
  await expect(page.getByTestId("tile-upload")).not.toContainText("In the queue");
});

/** Counts the requests of an API path a page makes. */
function counting(page: Page, path: string): () => number {
  let count = 0;
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === `/api/v1${path}`) count += 1;
  });
  return () => count;
}

/** Holds every coverage read without an answer until the test ends. */
async function hangCoverage(page: Page): Promise<() => void> {
  let release = () => {};
  const held = new Promise<void>((done) => {
    release = done;
  });
  await page.route("**/api/v1/stats/recordings/coverage?*", async (route) => {
    await held;
    await route.fallback().catch(() => {});
  });
  return release;
}

/** Counts the coverage reads the page called off. */
function calledOff(page: Page): () => number {
  let count = 0;
  page.on("requestfailed", (request) => {
    if (new URL(request.url()).pathname === "/api/v1/stats/recordings/coverage") count += 1;
  });
  return () => count;
}

test("a hanging coverage read is not asked again as the clock ticks", async ({ page }) => {
  await playBack(page, {}, { ticking: true });
  const release = await hangCoverage(page);
  const coverage = counting(page, "/stats/recordings/coverage");
  const summary = counting(page, "/stats/summary");
  await page.goto("/");
  await expect.poll(coverage).toBe(1);
  await expect.poll(summary).toBe(1);
  // Two ticks: the cards whose answer came are read again, coverage is not.
  await page.clock.runFor(60_000);
  await expect.poll(summary).toBe(2);
  await page.clock.runFor(60_000);
  await expect.poll(summary).toBe(3);
  expect(coverage()).toBe(1);
  release();
});

test("another range calls off the coverage read still on its way", async ({ page }, testInfo) => {
  await playBack(page, {}, { ticking: true });
  const release = await hangCoverage(page);
  const coverage = counting(page, "/stats/recordings/coverage");
  const off = calledOff(page);
  await page.goto("/");
  await expect.poll(coverage).toBe(1);
  if (onPhone(testInfo.project.name)) {
    await page.getByTestId("range-chip").click();
    await page.getByTestId("range-sheet").getByRole("radio", { name: "7 days" }).click();
  } else {
    await page.getByTestId("range-control").getByRole("radio", { name: "7 days" }).click();
  }
  await expect(page).toHaveURL(/[?&]range=7d\b/);
  await expect.poll(off).toBe(1);
  await expect.poll(coverage).toBe(2);
  release();
});

test("leaving the Overview calls off its coverage read", async ({ page }, testInfo) => {
  await playBack(page, {}, { ticking: true });
  const release = await hangCoverage(page);
  const coverage = counting(page, "/stats/recordings/coverage");
  const off = calledOff(page);
  await page.goto("/");
  await expect.poll(coverage).toBe(1);
  const nav = onPhone(testInfo.project.name)
    ? page.getByTestId("tab-bar")
    : page.getByTestId("menu");
  await nav.getByRole("link", { name: "Station" }).click();
  await expect(page).toHaveURL(/\/station\b/);
  await expect.poll(off).toBe(1);
  release();
});

test("a season is read again every quarter of an hour, not every minute", async ({ page }) => {
  await playBack(page, {}, { ticking: true });
  // The recorded station serves no coverage for a season; the summary and the
  // timeline stand for every card of the page.
  const summary = counting(page, "/stats/summary");
  const timeline = counting(page, "/stats/detections/timeline");
  await page.goto("/?range=season");
  await expect.poll(summary).toBe(1);
  await expect.poll(timeline).toBe(1);
  await page.clock.runFor(5 * 60_000);
  // Give a read the ticks might have started the time to show up.
  await page.waitForTimeout(300);
  expect(summary()).toBe(1);
  expect(timeline()).toBe(1);
  await page.clock.runFor(10 * 60_000);
  await expect.poll(summary).toBe(2);
  await expect.poll(timeline).toBe(2);
});

test("operational health tiles come before range counts on every viewport", async ({
  page,
}, testInfo) => {
  await playBack(page, reported);
  await page.goto("/?range=season");
  await expect(page.getByTestId("tile-recording")).toContainText("1 of 2");
  await expect(page.getByTestId("tile-detections")).toContainText(
    number.format(recorded.summary.season.detection_count),
  );

  const ids = await page
    .locator('[data-testid^="tile-"]')
    .evaluateAll((nodes) =>
      nodes
        .map((node) => node.getAttribute("data-testid"))
        .filter((id): id is string => id !== null && !id.endsWith("-label")),
    );
  expect(ids).toEqual([
    "tile-recording",
    "tile-storage",
    "tile-upload",
    "tile-analysis",
    "tile-detections",
    "tile-species",
    "tile-recorded",
  ]);

  const recordingBox = await page.getByTestId("tile-recording").boundingBox();
  const storageBox = await page.getByTestId("tile-storage").boundingBox();
  const uploadBox = await page.getByTestId("tile-upload").boundingBox();
  const analysisBox = await page.getByTestId("tile-analysis").boundingBox();
  const detectionsBox = await page.getByTestId("tile-detections").boundingBox();
  expect(recordingBox).not.toBeNull();
  expect(storageBox).not.toBeNull();
  expect(uploadBox).not.toBeNull();
  expect(analysisBox).not.toBeNull();
  expect(detectionsBox).not.toBeNull();
  if (!recordingBox || !storageBox || !uploadBox || !analysisBox || !detectionsBox) return;

  expect(recordingBox.y).toBeLessThan(detectionsBox.y);
  expect(storageBox.y).toBeLessThan(detectionsBox.y);
  expect(uploadBox.y).toBeLessThan(detectionsBox.y);
  expect(analysisBox.y).toBeLessThan(detectionsBox.y);

  if (onPhone(testInfo.project.name)) {
    const headBox = await page.getByTestId("phone-head").boundingBox();
    const tabBox = await page.getByTestId("tab-bar").boundingBox();
    expect(headBox).not.toBeNull();
    expect(tabBox).not.toBeNull();
    if (!headBox || !tabBox) return;

    for (const box of [recordingBox, storageBox, uploadBox, analysisBox]) {
      expect(box.y).toBeGreaterThanOrEqual(headBox.y + headBox.height - 1);
      expect(box.y + box.height).toBeLessThanOrEqual(tabBox.y);
      expect(box.x).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width).toBeLessThanOrEqual(412);
    }
  }
});

test("on a phone in German, all four operational tiles fit in the first viewport", async ({
  page,
}, testInfo) => {
  test.skip(!onPhone(testInfo.project.name), "phone first-viewport check");
  await page.addInitScript(() => localStorage.setItem("silvasonic.locale", "de"));
  await playBack(page, reported);
  await page.goto("/?range=season");
  await expect(page.getByTestId("tile-recording")).toContainText("1 von 2");
  await expect(page.getByTestId("tile-storage")).toContainText("%");
  await expect(page.getByTestId("tile-upload")).toContainText("12");
  await expect(page.getByTestId("tile-analysis")).toContainText("3");

  const headBox = await page.getByTestId("phone-head").boundingBox();
  const tabBox = await page.getByTestId("tab-bar").boundingBox();
  expect(headBox).not.toBeNull();
  expect(tabBox).not.toBeNull();
  if (!headBox || !tabBox) return;

  for (const testid of [
    "tile-recording",
    "tile-storage",
    "tile-upload",
    "tile-analysis",
  ] as const) {
    const box = await page.getByTestId(testid).boundingBox();
    expect(box).not.toBeNull();
    if (!box) continue;
    expect(box.y).toBeGreaterThanOrEqual(headBox.y + headBox.height - 1);
    expect(box.y + box.height).toBeLessThanOrEqual(tabBox.y);
    expect(box.x).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width).toBeLessThanOrEqual(412);
  }
});

test("operational tiles show state marks and words for warning, ok, critical, neutral and unknown", async ({
  page,
}) => {
  await playBack(page, reported);
  await page.goto("/");
  await expect(page.getByTestId("tile-recording")).toHaveAttribute("data-tile-state", "warning");
  await expect(page.getByTestId("tile-recording").locator('[data-tone="warning"]')).toBeVisible();
  await expect(page.getByTestId("tile-recording")).toContainText("Degraded");
  await expect(page.getByTestId("tile-storage")).toHaveAttribute("data-tile-state", "ok");
  await expect(page.getByTestId("tile-storage").locator('[data-tone="success"]')).toBeVisible();
  await expect(page.getByTestId("tile-storage")).toContainText("Normal");
  await expect(page.getByTestId("tile-upload")).toHaveAttribute("data-tile-state", "neutral");
  await expect(page.getByTestId("tile-upload").locator('[data-tone="neutral"]')).toBeVisible();

  // Critical states across all three tiles.
  await page.unrouteAll();
  await playBack(page, {
    ...reported,
    "/station/status": {
      ...reported["/station/status"],
      state: "error",
      recording: {
        ...reported["/station/status"].recording,
        recording_count: 0,
        expected_count: 2,
      },
    },
    "/storage": { ...recorded.storage, used_percent: 85, retention_level: "critical" },
    "/sync": { ...reported["/sync"], state: "failing" },
  });
  await page.reload();
  await expect(page.getByTestId("tile-recording")).toHaveAttribute("data-tile-state", "critical");
  await expect(page.getByTestId("tile-recording").locator('[data-tone="danger"]')).toBeVisible();
  await expect(page.getByTestId("tile-recording")).toContainText("Not recording");
  await expect(page.getByTestId("tile-storage")).toHaveAttribute("data-tile-state", "critical");
  await expect(page.getByTestId("tile-storage").locator('[data-tone="danger"]')).toBeVisible();
  await expect(page.getByTestId("tile-storage")).toContainText("Critical");
  await expect(page.getByTestId("tile-upload")).toHaveAttribute("data-tile-state", "critical");
  await expect(page.getByTestId("tile-upload").locator('[data-tone="danger"]')).toBeVisible();
  await expect(page.getByTestId("tile-upload")).toContainText("Failing");

  // Unavailable endpoints show unknown with a hollow dot and a word.
  await page.unrouteAll();
  await playBack(page);
  await page.reload();
  await expect(page.getByTestId("tile-recording")).toHaveAttribute("data-tile-state", "unknown");
  await expect(page.getByTestId("tile-recording").locator('[data-tone="unknown"]')).toBeVisible();
  await expect(page.getByTestId("tile-recording")).toContainText("Unknown");
  await expect(page.getByTestId("tile-upload")).toHaveAttribute("data-tile-state", "unknown");
  await expect(page.getByTestId("tile-upload").locator('[data-tone="unknown"]')).toBeVisible();
  await expect(page.getByTestId("tile-upload")).toContainText("Unknown");
});

test("open alerts appear in a strip above the tiles and colour the bell badge critical", async ({
  page,
}, testInfo) => {
  const secondMic = recorded.microphones.items[1];
  await playBack(page, {
    ...reported,
    "/alerts": {
      items: [
        {
          id: "270c9a53-e930-52cb-b2eb-994272c73bfb",
          code: "storage.warning",
          severity: "warning",
          state: "active",
          subject: null,
          params: { used_percent: 72 },
          raised_at: "2026-12-05T12:00:00Z",
        },
        {
          id: "270c9a53-e930-52cb-b2eb-994272c73bfa",
          code: "analysis.lagging",
          severity: "warning",
          state: "active",
          subject: { type: "module", id: "bats" },
          params: { oldest_waiting_at: "2026-12-05T17:50:00Z", lagging_count: 18 },
          raised_at: "2026-12-05T18:20:00Z",
        },
        {
          id: "270c9a53-e930-52cb-b2eb-994272c73bfc",
          code: "storage.critical",
          severity: "critical",
          state: "active",
          subject: null,
          params: { used_percent: 88 },
          raised_at: "2026-12-05T18:00:00Z",
        },
        {
          id: "270c9a53-e930-52cb-b2eb-994272c73bf8",
          code: "recording.stalled",
          severity: "critical",
          state: "active",
          subject: { type: "microphone", id: secondMic?.id ?? "" },
          params: {},
          raised_at: "2026-12-05T18:10:00Z",
        },
      ],
      next_cursor: null,
    },
  });
  await page.goto("/?range=season");

  const strip = page.getByTestId("overview-alerts");
  await expect(strip).toBeVisible();
  await expect(strip).toHaveAttribute("data-severity", "critical");

  const items = page.getByTestId("overview-alerts-list").getByRole("listitem");
  await expect(items).toHaveCount(3);
  await expect(items.nth(0)).toContainText("A microphone is not recording");
  await expect(items.nth(1)).toContainText("Storage is almost full");
  await expect(items.nth(2)).toContainText("An analysis is not keeping up");

  // Strip sits above the operational tiles.
  const stripBox = await strip.boundingBox();
  const recordingBox = await page.getByTestId("tile-recording").boundingBox();
  expect(stripBox).not.toBeNull();
  expect(recordingBox).not.toBeNull();
  if (stripBox && recordingBox) {
    expect(stripBox.y + stripBox.height).toBeLessThanOrEqual(recordingBox.y + 1);
  }

  // On a phone, all three operational tiles still fit above the tab bar with three open alerts.
  if (onPhone(testInfo.project.name)) {
    const tabBox = await page.getByTestId("tab-bar").boundingBox();
    expect(tabBox).not.toBeNull();
    if (tabBox) {
      for (const testid of ["tile-recording", "tile-storage", "tile-upload"] as const) {
        const box = await page.getByTestId(testid).boundingBox();
        expect(box).not.toBeNull();
        if (box) expect(box.y + box.height).toBeLessThanOrEqual(tabBox.y);
      }
    }
  }

  // Bell badge takes the critical colour.
  const badge = page.getByTestId("notifications-badge");
  await expect(badge).toHaveText("4");
  await expect(badge).toHaveAttribute("data-severity", "critical");
  const isDangerBg = await badge.evaluate((el) => {
    const probe = document.createElement("span");
    probe.style.backgroundColor = "var(--arbo-danger)";
    document.body.appendChild(probe);
    const expected = getComputedStyle(probe).backgroundColor;
    probe.remove();
    return getComputedStyle(el).backgroundColor === expected;
  });
  expect(isDangerBg).toBe(true);

  // Link leads to all alerts on Station › Diagnostics.
  const allLink = page.getByTestId("overview-alerts-all");
  await expect(allLink).toBeVisible();
  await allLink.click();
  await expect(page).toHaveURL(/\/station\/diagnostics\?range=season$/);
});

test("no alert strip appears when none is open, and warning-only alerts keep the warning bell badge", async ({
  page,
}) => {
  await playBack(page, {
    ...reported,
    "/alerts": { items: [], next_cursor: null },
  });
  await page.goto("/");
  await expect(page.getByTestId("tile-recording")).toContainText("1 of 2");
  await expect(page.getByTestId("overview-alerts")).toHaveCount(0);

  await page.unrouteAll();
  await playBack(page, {
    ...reported,
    "/alerts": {
      items: [
        {
          id: "270c9a53-e930-52cb-b2eb-994272c73bfb",
          code: "storage.warning",
          severity: "warning",
          state: "active",
          subject: null,
          params: { used_percent: 72 },
          raised_at: "2026-12-05T12:00:00Z",
        },
      ],
      next_cursor: null,
    },
  });
  await page.reload();
  await expect(page.getByTestId("overview-alerts")).toBeVisible();
  await expect(page.getByTestId("overview-alerts")).toHaveAttribute("data-severity", "warning");
  await expect(page.getByTestId("overview-alerts-list").getByRole("listitem")).toHaveCount(1);
  await expect(page.getByTestId("notifications-badge")).toHaveAttribute("data-severity", "warning");
});

test("upload tile never says up to date while files wait in the queue", async ({ page }) => {
  await playBack(page, reported);
  await page.goto("/");
  const tile = page.getByTestId("tile-upload");
  await expect(tile).toContainText("12");
  await expect(tile).toContainText("In the queue");
  await expect(tile).toContainText("Waiting");
  await expect(tile).toContainText("Last success:");
  await expect(tile).not.toContainText("Up to date");

  // With an empty queue in idle state it says up to date.
  await page.unrouteAll();
  await playBack(page, {
    ...reported,
    "/sync": { ...reported["/sync"], state: "idle", pending_count: 0, pending_bytes: 0 },
  });
  await page.reload();
  await expect(tile).toContainText("0");
  await expect(tile).toContainText("Up to date");
  await expect(tile).toHaveAttribute("data-tile-state", "ok");

  // Same guarantee in German.
  await page.unrouteAll();
  await page.addInitScript(() => localStorage.setItem("silvasonic.locale", "de"));
  await playBack(page, reported);
  await page.reload();
  await expect(tile).toContainText("12");
  await expect(tile).toContainText("In der Warteschlange");
  await expect(tile).toContainText("Wartet");
  await expect(tile).toContainText("Letzter Erfolg:");
  await expect(tile).not.toContainText("Aktuell");
});

test("when only some overview requests fail, only the failing card says so", async ({ page }) => {
  await playBack(page, reported);
  await page.route("**/api/v1/storage", (route) => route.abort("connectionrefused"));
  await page.goto("/");
  await expect(page.getByTestId("overview-unreachable")).toHaveCount(0);
  await expect(page.getByTestId("tile-storage").getByRole("alert")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(1);
  await expect(page.getByTestId("tile-recording")).toContainText("1 of 2");
  await expect(page.getByTestId("tile-detections")).toContainText(
    number.format(recorded.summary.today.detection_count),
  );
});

test("an unreachable overview recovers by itself when the station answers again", async ({
  page,
}) => {
  let offline = true;
  await playBack(page, reported, { ticking: true });
  await page.route("**/api/v1/**", async (route) => {
    if (offline) {
      await route.abort("connectionrefused");
      return;
    }
    await route.fallback();
  });
  await page.goto("/?range=season");
  await expect(page.getByTestId("overview-unreachable")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(1);

  offline = false;
  await page.clock.runFor(30_000);
  await expect(page.getByTestId("overview-unreachable")).toHaveCount(0);
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(page.getByTestId("tile-recording")).toContainText("1 of 2");
  await expect(page.getByTestId("tile-detections")).toContainText(
    number.format(recorded.summary.season.detection_count),
  );
});

test("navigating to overview while offline shows one unreachable notice even after live status succeeded earlier", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  let offline = false;
  await playBack(page, reported, { ticking: true });
  await page.route("**/api/v1/**", async (route) => {
    if (offline) {
      await route.abort("connectionrefused");
      return;
    }
    await route.fallback();
  });
  await page.goto("/discover");
  const head = page.getByRole(phone ? "link" : "button", { name: /^Station: / });
  await expect(head.locator("[data-tone]")).toHaveAttribute("data-tone", "warning");

  offline = true;
  const nav = page.getByTestId(phone ? "tab-bar" : "menu");
  await nav.getByRole("link", { name: phone ? "Today" : "Overview" }).click();
  await expect(page.getByTestId("overview-unreachable")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(1);

  await page.clock.runFor(30_000);
  await expect(page.getByTestId("overview-unreachable")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(1);

  offline = false;
  await page.clock.runFor(30_000);
  await expect(page.getByTestId("overview-unreachable")).toHaveCount(0);
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(page.getByTestId("tile-recording")).toContainText("1 of 2");
});

test("changing time range on overview while offline shows one unreachable notice and recovers", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  let offline = false;
  await playBack(page, reported, { ticking: true });
  await page.route("**/api/v1/**", async (route) => {
    if (offline) {
      await route.abort("connectionrefused");
      return;
    }
    await route.fallback();
  });
  await page.goto("/");
  await expect(page.getByTestId("tile-recording")).toContainText("1 of 2");

  offline = true;
  if (phone) {
    await page.getByTestId("range-chip").click();
    await page.getByTestId("range-sheet").getByRole("radio", { name: "7 days" }).click();
  } else {
    await page.getByTestId("range-control").getByRole("radio", { name: "7 days" }).click();
  }
  await expect(page.getByTestId("overview-unreachable")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(1);

  await page.clock.runFor(30_000);
  await expect(page.getByTestId("overview-unreachable")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(1);

  offline = false;
  await page.clock.runFor(30_000);
  await expect(page.getByTestId("overview-unreachable")).toHaveCount(0);
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(page.getByTestId("tile-recording")).toContainText("1 of 2");
});

test("out-of-phase recovery from unreachable never floods alerts and restores range cards", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  let offline = false;
  await playBack(page, reported, { ticking: true });
  await page.route("**/api/v1/**", async (route) => {
    if (offline) {
      await route.abort("connectionrefused");
      return;
    }
    await route.fallback();
  });

  // Start on another route and spend 10 s there so station.start()'s 30 s timer
  // fires out of phase with Overview's own 30 s timer.
  await page.goto("/discover?range=season");
  const head = page.getByRole(phone ? "link" : "button", { name: /^Station: / });
  await expect(head.locator("[data-tone]")).toHaveAttribute("data-tone", "warning");
  await page.clock.runFor(10_000);

  offline = true;
  const nav = page.getByTestId(phone ? "tab-bar" : "menu");
  await nav.getByRole("link", { name: phone ? "Today" : "Overview" }).click();
  await expect(page.getByTestId("overview-unreachable")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(1);

  await page.clock.runFor(15_000);
  await expect(page.getByTestId("overview-unreachable")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(1);

  // Station recovers at t = 25 s; at t = 30 s station.refresh() fires 10 s before
  // Overview's timer. Overview must never flash multiple alert cards or leave
  // range cards stranded broken.
  offline = false;
  await page.clock.runFor(5_000);
  await expect(head.locator("[data-tone]")).toHaveAttribute("data-tone", "warning");
  expect(await page.getByRole("alert").count()).toBeLessThanOrEqual(1);

  await page.clock.runFor(15_000);
  await expect(page.getByTestId("overview-unreachable")).toHaveCount(0);
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(page.getByTestId("tile-recording")).toContainText("1 of 2");
  await expect(page.getByTestId("tile-detections")).toContainText(
    number.format(recorded.summary.season.detection_count),
  );
});

test("overview-first automatic recovery refreshes live tiles and bell without flashing alerts", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const secondMic = recorded.microphones.items[1];
  const criticalAlert = {
    id: "270c9a53-e930-52cb-b2eb-994272c73bf8",
    code: "recording.stalled",
    severity: "critical" as const,
    state: "active" as const,
    subject: { type: "microphone", id: secondMic?.id ?? "" },
    params: {},
    raised_at: "2026-12-05T18:10:00Z",
  };

  let offline = true;
  let statusAfterRecovery = 0;
  await playBack(page, reported, { ticking: true });
  await page.route("**/api/v1/**", async (route) => {
    if (offline) {
      await route.abort("connectionrefused");
      return;
    }
    const url = new URL(route.request().url());
    if (url.pathname === "/api/v1/station/status") statusAfterRecovery += 1;
    if (url.pathname === "/api/v1/alerts") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items: [criticalAlert], next_cursor: null }),
      });
      return;
    }
    await route.fallback();
  });

  // Start offline on another route at t = 0 so station.start()'s 30 s timer
  // ticks at t = 30 s and t = 60 s.
  await page.goto("/discover?range=season");
  const nav = page.getByTestId(phone ? "tab-bar" : "menu");
  await expect(nav).toBeVisible();
  await expect(page.getByRole("alert").first()).toBeVisible();
  await page.clock.runFor(10_000);

  // Navigate to Overview at t = 10 s: Overview's 30 s retry fires at t = 40 s.
  await nav.getByRole("link", { name: phone ? "Today" : "Overview" }).click();
  await expect(page.getByTestId("overview-unreachable")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(1);

  // Advance past station.start()'s failed t = 30 s tick to t = 35 s, then recover.
  await page.clock.runFor(25_000);
  await expect(page.getByTestId("overview-unreachable")).toBeVisible();
  offline = false;

  // At t = 40 s Overview's retry fires 20 s before station.start()'s t = 60 s tick.
  await page.clock.runFor(5_000);
  await expect(page.getByTestId("overview-unreachable")).toHaveCount(0);
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(page.getByTestId("tile-recording")).toHaveAttribute("data-tile-state", "warning");
  await expect(page.getByTestId("tile-recording")).toContainText("1 of 2");
  await expect(page.getByTestId("tile-upload")).toHaveAttribute("data-tile-state", "neutral");
  await expect(page.getByTestId("tile-upload")).toContainText("12");
  await expect(page.getByTestId("tile-detections")).toContainText(
    number.format(recorded.summary.season.detection_count),
  );
  await expect(page.getByTestId("overview-alerts")).toHaveAttribute("data-severity", "critical");
  await expect(page.getByTestId("notifications-badge")).toHaveText("1");
  await expect(page.getByTestId("notifications-badge")).toHaveAttribute(
    "data-severity",
    "critical",
  );

  // Live refresh stays bounded to a single recovery check (no reactive loop).
  await page.clock.runFor(5_000);
  expect(statusAfterRecovery).toBeLessThanOrEqual(1);
});

test("cached-online overview-first recovery clears stale live tiles immediately", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  let offline = false;
  await playBack(page, reported, { ticking: true });
  await page.route("**/api/v1/**", async (route) => {
    if (offline) {
      await route.abort("connectionrefused");
      return;
    }
    await route.fallback();
  });

  // Start online on /discover at t = 0 so live singletons cache fresh ok data.
  await page.goto("/discover?range=season");
  const head = page.getByRole(phone ? "link" : "button", { name: /^Station: / });
  await expect(head.locator("[data-tone]")).toHaveAttribute("data-tone", "warning");
  await page.clock.runFor(10_000);

  // Go offline at t = 10 s and navigate to Overview (retry fires at t = 40 s).
  offline = true;
  const nav = page.getByTestId(phone ? "tab-bar" : "menu");
  await nav.getByRole("link", { name: phone ? "Today" : "Overview" }).click();
  await expect(page.getByTestId("overview-unreachable")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(1);

  // Advance past station.start()'s failed t = 30 s tick to t = 35 s, then recover.
  await page.clock.runFor(25_000);
  await expect(page.getByTestId("overview-unreachable")).toBeVisible();
  offline = false;

  // At t = 40 s Overview's retry clears stale live tiles before t = 60 s.
  await page.clock.runFor(5_000);
  await expect(page.getByTestId("overview-unreachable")).toHaveCount(0);
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(page.getByTestId("query-stale")).toHaveCount(0);
  await expect(page.getByTestId("tile-recording")).toHaveAttribute("data-tile-state", "warning");
  await expect(page.getByTestId("tile-recording")).toContainText("1 of 2");
  await expect(page.getByTestId("tile-upload")).toHaveAttribute("data-tile-state", "neutral");
  await expect(page.getByTestId("tile-upload")).toContainText("12");
});

test("switching range on an unreachable overview after recovery restores live tiles and bell", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const secondMic = recorded.microphones.items[1];
  const criticalAlert = {
    id: "270c9a53-e930-52cb-b2eb-994272c73bf8",
    code: "recording.stalled",
    severity: "critical" as const,
    state: "active" as const,
    subject: { type: "microphone", id: secondMic?.id ?? "" },
    params: {},
    raised_at: "2026-12-05T18:10:00Z",
  };

  let offline = true;
  let statusAfterRecovery = 0;
  await playBack(page, reported, { ticking: true });
  await page.route("**/api/v1/**", async (route) => {
    if (offline) {
      await route.abort("connectionrefused");
      return;
    }
    const url = new URL(route.request().url());
    if (url.pathname === "/api/v1/station/status") statusAfterRecovery += 1;
    if (url.pathname === "/api/v1/alerts") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items: [criticalAlert], next_cursor: null }),
      });
      return;
    }
    await route.fallback();
  });

  await page.goto("/");
  await expect(page.getByTestId("overview-unreachable")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(1);
  await expect(page.getByTestId("notifications-badge")).toHaveCount(0);

  await page.clock.runFor(5_000);
  offline = false;

  if (phone) {
    await page.getByTestId("range-chip").click();
    await page.getByTestId("range-sheet").getByRole("radio", { name: "7 days" }).click();
  } else {
    await page.getByTestId("range-control").getByRole("radio", { name: "7 days" }).click();
  }

  await expect(page.getByTestId("overview-unreachable")).toHaveCount(0);
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(page.getByTestId("tile-recording")).toHaveAttribute("data-tile-state", "warning");
  await expect(page.getByTestId("tile-recording")).toContainText("1 of 2");
  await expect(page.getByTestId("tile-upload")).toHaveAttribute("data-tile-state", "neutral");
  await expect(page.getByTestId("tile-upload")).toContainText("12");
  await expect(page.getByTestId("overview-alerts")).toHaveAttribute("data-severity", "critical");
  await expect(page.getByTestId("notifications-badge")).toHaveText("1");
  await expect(page.getByTestId("notifications-badge")).toHaveAttribute(
    "data-severity",
    "critical",
  );

  await page.waitForTimeout(500);
  expect(statusAfterRecovery).toBeLessThanOrEqual(1);
});

test("live status re-check stays bounded over a simulated minute when all page queries fail and live status answers 200", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const PAGE_PATHS = new Set([
    "/api/v1/stats/summary",
    "/api/v1/detections",
    "/api/v1/species",
    "/api/v1/stats/detections/timeline",
    "/api/v1/stats/detections/heatmap",
    "/api/v1/stats/recordings/coverage",
    "/api/v1/storage",
    "/api/v1/alerts",
  ]);
  let failPageQueries = false;
  let statusRequests = 0;
  let syncRequests = 0;

  await playBack(page, reported, { ticking: true });
  await page.route("**/api/v1/**", async (route) => {
    const pathname = new URL(route.request().url()).pathname;
    if (failPageQueries && PAGE_PATHS.has(pathname)) {
      await route.abort("connectionrefused");
      return;
    }
    if (failPageQueries && pathname === "/api/v1/station/status") statusRequests += 1;
    if (failPageQueries && pathname === "/api/v1/sync") syncRequests += 1;
    await route.fallback();
  });

  // Start online on /discover so station.status and station.sync hold fresh ok data.
  await page.goto("/discover");
  const head = page.getByRole(phone ? "link" : "button", { name: /^Station: / });
  await expect(head.locator("[data-tone]")).toHaveAttribute("data-tone", "warning");

  // Fail all Overview page queries while /station/status and /sync keep answering 200 OK.
  failPageQueries = true;
  const nav = page.getByTestId(phone ? "tab-bar" : "menu");
  await nav.getByRole("link", { name: phone ? "Today" : "Overview" }).click();
  await expect(page.getByTestId("tile-detections").getByRole("alert")).toBeVisible();

  // Wait 500 ms wall-clock to expose any unthrottled reactive microtask storm.
  await page.waitForTimeout(500);
  // Advance fake timers across a full simulated minute (60 s).
  for (let step = 0; step < 6; step++) {
    await page.clock.runFor(10_000);
  }

  // Bound: at most 1 edge re-check on entry + 2 regular 30 s station.start() ticks = 3.
  const MAX_REQUESTS_PER_MINUTE = 3;
  expect(statusRequests).toBeLessThanOrEqual(MAX_REQUESTS_PER_MINUTE);
  expect(syncRequests).toBeLessThanOrEqual(MAX_REQUESTS_PER_MINUTE);
});

test("brief station blip during navigation or range switch triggers at most one live re-check", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const PAGE_PATHS = new Set([
    "/api/v1/stats/summary",
    "/api/v1/detections",
    "/api/v1/species",
    "/api/v1/stats/detections/timeline",
    "/api/v1/stats/detections/heatmap",
    "/api/v1/stats/recordings/coverage",
    "/api/v1/storage",
    "/api/v1/alerts",
  ]);
  let failOnce = false;
  let countLive = false;
  let statusRequests = 0;

  await playBack(page, reported);
  await page.route("**/api/v1/**", async (route) => {
    const pathname = new URL(route.request().url()).pathname;
    if (failOnce && PAGE_PATHS.has(pathname)) {
      await route.abort("connectionrefused");
      return;
    }
    if (countLive && pathname === "/api/v1/station/status") {
      statusRequests += 1;
      // Station recovered right as the live re-check runs.
      failOnce = false;
    }
    await route.fallback();
  });

  await page.goto("/discover");
  const head = page.getByRole(phone ? "link" : "button", { name: /^Station: / });
  await expect(head.locator("[data-tone]")).toHaveAttribute("data-tone", "warning");

  failOnce = true;
  countLive = true;
  const nav = page.getByTestId(phone ? "tab-bar" : "menu");
  await nav.getByRole("link", { name: phone ? "Today" : "Overview" }).click();
  await expect(page.getByTestId("tile-detections").getByRole("alert")).toBeVisible();
  await page.waitForTimeout(500);

  // At most one re-check after the brief blip (no reactive request storm).
  expect(statusRequests).toBeLessThanOrEqual(1);
});

test("on a phone, the range chip of every tile stays on the same line as its label", async ({
  page,
}, testInfo) => {
  test.skip(!onPhone(testInfo.project.name), "phone tile header wrapping check");
  await page.addInitScript(() => localStorage.setItem("silvasonic.locale", "de"));
  await playBack(page, reported);

  for (const route of ["/?range=season", "/?range=30d"]) {
    await page.goto(route);
    await expect(page.getByTestId("tile-detections")).toBeVisible();
    for (const testid of ["tile-detections", "tile-species", "tile-recorded"] as const) {
      const tile = page.getByTestId(testid);
      const heading = tile.locator("h3");
      const chip = tile.locator('[data-follows="range"]');
      const [tileBox, headingBox, chipBox] = await Promise.all([
        tile.boundingBox(),
        heading.boundingBox(),
        chip.boundingBox(),
      ]);
      expect(tileBox).not.toBeNull();
      expect(headingBox).not.toBeNull();
      expect(chipBox).not.toBeNull();
      if (!tileBox || !headingBox || !chipBox) continue;

      // Chip and heading share one row (never wrapped onto a second line).
      expect(chipBox.y).toBeLessThan(headingBox.y + headingBox.height);
      expect(headingBox.y).toBeLessThan(chipBox.y + chipBox.height);
      expect(chipBox.x).toBeGreaterThanOrEqual(headingBox.x + headingBox.width - 1);
      expect(chipBox.x + chipBox.width).toBeLessThanOrEqual(tileBox.x + tileBox.width + 1);
    }
  }
});

test("tile headings stay readable and range chips never overflow on custom ranges or 30d", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await page.addInitScript(() => localStorage.setItem("silvasonic.locale", "de"));
  await playBack(page, reported);

  const cases: { route: string; testids: readonly string[] }[] = [
    {
      route: "/?range=30d",
      testids: ["tile-detections", "tile-species", "tile-recorded"],
    },
    {
      route: "/?from=2026-11-01T06:00&to=2026-12-05T18:00",
      testids: ["tile-detections", "tile-species", "tile-recorded"],
    },
    {
      route: "/?from=2026-12-05T23:00&to=2026-12-06T00:00",
      testids: ["tile-detections", "tile-species", "tile-recorded"],
    },
    {
      route: "/discover/statistics?range=30d",
      testids: ["statistics-detections", "statistics-species"],
    },
    {
      route: "/discover/statistics?from=2026-11-01T06:00&to=2026-12-05T18:00",
      testids: ["statistics-detections", "statistics-species"],
    },
  ];

  for (const { route, testids } of cases) {
    await page.goto(route);
    for (const testid of testids) {
      const tile = page.getByTestId(testid);
      await expect(tile).toBeVisible();
      const heading = tile.locator("h3");
      const chip = tile.locator('[data-follows="range"]');
      const [tileBox, headingBox, chipBox, headingOverflow] = await Promise.all([
        tile.boundingBox(),
        heading.boundingBox(),
        chip.boundingBox(),
        heading.evaluate((el) => el.scrollWidth - el.clientWidth),
      ]);
      expect(tileBox, `${route} ${testid} tile`).not.toBeNull();
      expect(headingBox, `${route} ${testid} heading`).not.toBeNull();
      expect(chipBox, `${route} ${testid} chip`).not.toBeNull();
      if (!tileBox || !headingBox || !chipBox) continue;

      expect(headingBox.width, `${route} ${testid} heading width`).toBeGreaterThan(30);
      expect(headingOverflow, `${route} ${testid} heading truncation`).toBeLessThanOrEqual(1);
      if (phone) {
        // U-6: on a phone the range chip never wraps onto a line of its own.
        expect(chipBox.y, `${route} ${testid} chip top`).toBeLessThan(
          headingBox.y + headingBox.height,
        );
        expect(headingBox.y, `${route} ${testid} heading top`).toBeLessThan(
          chipBox.y + chipBox.height,
        );
        expect(chipBox.x, `${route} ${testid} overlap`).toBeGreaterThanOrEqual(
          headingBox.x + headingBox.width - 1,
        );
      } else {
        // On desktop, narrow breakpoints or wide custom ranges may wrap cleanly
        // below the heading instead of truncating, without overlapping it.
        const sameRow = chipBox.y < headingBox.y + headingBox.height - 1;
        if (sameRow) {
          expect(chipBox.x, `${route} ${testid} overlap`).toBeGreaterThanOrEqual(
            headingBox.x + headingBox.width - 1,
          );
        } else {
          expect(chipBox.y, `${route} ${testid} wrap clearance`).toBeGreaterThanOrEqual(
            headingBox.y + headingBox.height - 1,
          );
        }
      }
      expect(chipBox.x + chipBox.width, `${route} ${testid} right overflow`).toBeLessThanOrEqual(
        tileBox.x + tileBox.width + 1,
      );
    }
  }
});

test("on a 1280px desktop in German, 30d tile headings and range chips never truncate", async ({
  page,
}, testInfo) => {
  test.skip(onPhone(testInfo.project.name), "desktop 1280px breakpoint check");
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.addInitScript(() => localStorage.setItem("silvasonic.locale", "de"));
  await playBack(page, reported);
  await page.goto("/?range=30d");

  for (const testid of ["tile-detections", "tile-species", "tile-recorded"] as const) {
    const tile = page.getByTestId(testid);
    await expect(tile).toBeVisible();
    const heading = tile.locator("h3");
    const chip = tile.locator('[data-follows="range"]');
    const [tileBox, headingBox, chipBox, headingOverflow, chipOverflow] = await Promise.all([
      tile.boundingBox(),
      heading.boundingBox(),
      chip.boundingBox(),
      heading.evaluate((el) => el.scrollWidth - el.clientWidth),
      chip.evaluate((el) => el.scrollWidth - el.clientWidth),
    ]);
    expect(tileBox, `${testid} tile`).not.toBeNull();
    expect(headingBox, `${testid} heading`).not.toBeNull();
    expect(chipBox, `${testid} chip`).not.toBeNull();
    if (!tileBox || !headingBox || !chipBox) continue;

    expect(headingOverflow, `${testid} heading truncation`).toBeLessThanOrEqual(1);
    expect(chipOverflow, `${testid} chip truncation`).toBeLessThanOrEqual(1);
    expect(chipBox.x + chipBox.width, `${testid} right overflow`).toBeLessThanOrEqual(
      tileBox.x + tileBox.width + 1,
    );
  }
});

test("bell badge recovers with overview after unreachable and updates when new alerts arrive", async ({
  page,
}) => {
  const secondMic = recorded.microphones.items[1];
  const criticalAlert = {
    id: "270c9a53-e930-52cb-b2eb-994272c73bf8",
    code: "recording.stalled",
    severity: "critical" as const,
    state: "active" as const,
    subject: { type: "microphone", id: secondMic?.id ?? "" },
    params: {},
    raised_at: "2026-12-05T18:10:00Z",
  };

  let offline = true;
  let activeAlerts: (typeof criticalAlert)[] = [criticalAlert];
  await playBack(page, reported, { ticking: true });
  await page.route("**/api/v1/**", async (route) => {
    if (offline) {
      await route.abort("connectionrefused");
      return;
    }
    const url = new URL(route.request().url());
    if (url.pathname === "/api/v1/alerts") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items: activeAlerts, next_cursor: null }),
      });
      return;
    }
    await route.fallback();
  });

  await page.goto("/");
  await expect(page.getByTestId("overview-unreachable")).toBeVisible();
  await expect(page.getByTestId("notifications-badge")).toHaveCount(0);

  offline = false;
  await page.clock.runFor(30_000);
  await expect(page.getByTestId("overview-alerts")).toBeVisible();
  await expect(page.getByTestId("overview-alerts")).toHaveAttribute("data-severity", "critical");
  await expect(page.getByTestId("notifications-badge")).toHaveText("1");
  await expect(page.getByTestId("notifications-badge")).toHaveAttribute(
    "data-severity",
    "critical",
  );

  // Clearing alerts hides both strip and badge; a new critical alert raises both again.
  activeAlerts = [];
  await page.clock.runFor(30_000);
  await expect(page.getByTestId("overview-alerts")).toHaveCount(0);
  await expect(page.getByTestId("notifications-badge")).toHaveCount(0);

  activeAlerts = [criticalAlert];
  await page.clock.runFor(30_000);
  await expect(page.getByTestId("overview-alerts")).toBeVisible();
  await expect(page.getByTestId("notifications-badge")).toHaveText("1");
  await expect(page.getByTestId("notifications-badge")).toHaveAttribute(
    "data-severity",
    "critical",
  );
});

test("an info-only alert strip stays neutral instead of styling as a warning", async ({ page }) => {
  await playBack(page, {
    ...reported,
    "/alerts": {
      items: [
        {
          id: "270c9a53-e930-52cb-b2eb-994272c73bfd",
          code: "update.available",
          severity: "info",
          state: "active",
          subject: null,
          params: {},
          raised_at: "2026-12-05T18:30:00Z",
        },
      ],
      next_cursor: null,
    },
  });
  await page.goto("/");

  const strip = page.getByTestId("overview-alerts");
  await expect(strip).toBeVisible();
  await expect(strip).toHaveAttribute("data-severity", "info");
  await expect(strip.locator("h2 [data-tone]")).toHaveAttribute("data-tone", "neutral");
  await expect(
    page.getByTestId("overview-alerts-list").getByRole("listitem").first().locator("[data-tone]"),
  ).toHaveAttribute("data-tone", "neutral");

  const badge = page.getByTestId("notifications-badge");
  await expect(badge).toHaveText("1");
  await expect(badge).toHaveAttribute("data-severity", "info");
});

test("a partial failure of GET /alerts alone is reported on overview instead of silently omitted", async ({
  page,
}) => {
  await playBack(page, reported);
  await page.route("**/api/v1/alerts*", (route) =>
    route.fulfill({
      status: 500,
      contentType: "application/problem+json",
      body: JSON.stringify({
        type: "https://docs.silvasonic.de/api/problems#internal_error",
        title: "Internal Server Error",
        status: 500,
        code: "internal_error",
        detail: "alerts table unavailable",
      }),
    }),
  );
  await page.goto("/");

  await expect(page.getByTestId("overview-unreachable")).toHaveCount(0);
  await expect(page.getByTestId("tile-recording")).toContainText("1 of 2");
  const errorStrip = page.getByTestId("overview-alerts-error");
  await expect(errorStrip).toBeVisible();
  await expect(errorStrip).toHaveAttribute("role", "alert");
  await expect(errorStrip).toContainText("Active alerts");
  await expect(errorStrip.getByRole("link")).toHaveAttribute("href", /\/station\/diagnostics/);
  await expect(page.getByRole("alert")).toHaveCount(1);

  await page.unroute("**/api/v1/alerts*");
  await page.route("**/api/v1/alerts*", (route) => route.abort("connectionrefused"));
  await page.reload();

  await expect(page.getByTestId("overview-unreachable")).toHaveCount(0);
  await expect(errorStrip).toBeVisible();
  await expect(errorStrip).toContainText("The station does not answer");
  await expect(page.getByRole("alert")).toHaveCount(1);
});

test("a failed GET /alerts refresh shows the age of what is still displayed when empty or non-empty", async ({
  page,
}) => {
  // Case A: initially empty alerts, then 500 on 30 s refresh.
  let failAlerts: "none" | "500" | "abort" = "none";
  let alertItems: {
    id: string;
    code: string;
    severity: "warning";
    state: "active";
    subject: null;
    params: Record<string, unknown>;
    raised_at: string;
  }[] = [];

  await playBack(page, reported, { ticking: true });
  await page.route("**/api/v1/alerts*", async (route) => {
    if (failAlerts === "500") {
      await route.fulfill({
        status: 500,
        contentType: "application/problem+json",
        body: JSON.stringify({
          type: "https://docs.silvasonic.de/api/problems#internal_error",
          title: "Internal Server Error",
          status: 500,
          code: "internal_error",
          detail: "alerts table unavailable",
        }),
      });
      return;
    }
    if (failAlerts === "abort") {
      await route.abort("connectionrefused");
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ items: alertItems, next_cursor: null }),
    });
  });

  await page.goto("/");
  await expect(page.getByTestId("tile-recording")).toContainText("1 of 2");
  await expect(page.getByTestId("overview-alerts")).toHaveCount(0);
  await expect(page.getByTestId("overview-alerts-stale")).toHaveCount(0);

  failAlerts = "500";
  await page.clock.runFor(30_000);
  const staleEmpty = page.getByTestId("overview-alerts-stale");
  await expect(staleEmpty).toBeVisible();
  await expect(staleEmpty.getByTestId("query-stale")).toContainText("As of");
  await expect(staleEmpty).toContainText("No open alerts.");

  // Case B: recovers with 1 active warning alert, then aborts on next 30 s refresh.
  alertItems = [
    {
      id: "270c9a53-e930-52cb-b2eb-994272c73bfb",
      code: "storage.warning",
      severity: "warning",
      state: "active",
      subject: null,
      params: { used_percent: 72 },
      raised_at: "2026-12-05T12:00:00Z",
    },
  ];
  failAlerts = "none";
  await page.clock.runFor(30_000);
  const strip = page.getByTestId("overview-alerts");
  await expect(strip).toBeVisible();
  await expect(staleEmpty).toHaveCount(0);
  await expect(strip.getByTestId("query-stale")).toHaveCount(0);

  failAlerts = "abort";
  await page.clock.runFor(30_000);
  await expect(strip).toBeVisible();
  await expect(strip).toContainText("Storage is filling up");
  await expect(strip.getByTestId("query-stale")).toContainText("As of");
  await expect(strip.getByTestId("query-stale")).toContainText("The station does not answer");

  // Recovery clears staleness cleanly.
  failAlerts = "none";
  await page.clock.runFor(30_000);
  await expect(strip).toBeVisible();
  await expect(strip.getByTestId("query-stale")).toHaveCount(0);
});

test("transient 503 database_busy and calm problems on GET /alerts render as calm status, not role=alert", async ({
  page,
}) => {
  let busyAttempts = 0;
  await playBack(page, reported);
  await page.route("**/api/v1/alerts*", async (route) => {
    busyAttempts += 1;
    // Respond with 503 database_busy for the first attempts, then recover.
    if (busyAttempts <= 2) {
      await route.fulfill({
        status: 503,
        headers: { "Retry-After": "1" },
        contentType: "application/problem+json",
        body: JSON.stringify({
          type: "https://docs.silvasonic.de/api/problems#database_busy",
          title: "Database busy",
          status: 503,
          code: "database_busy",
          detail: "SQLite busy",
        }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ items: [], next_cursor: null }),
    });
  });

  await page.goto("/");
  await expect(page.getByTestId("query-busy")).toBeVisible();
  await expect(page.getByTestId("query-busy")).toHaveAttribute("role", "status");
  await expect(page.getByRole("alert")).toHaveCount(0);
  // Recovers automatically once Retry-After fires and clears the busy notice.
  await expect(page.getByTestId("query-busy")).toHaveCount(0, { timeout: 5_000 });

  // Calm schema mismatch renders role="status" (query-calm), not role="alert".
  await page.unroute("**/api/v1/alerts*");
  await page.route("**/api/v1/alerts*", (route) =>
    route.fulfill({
      status: 503,
      contentType: "application/problem+json",
      body: JSON.stringify({
        type: "https://docs.silvasonic.de/api/problems#database_schema_mismatch",
        title: "Database schema mismatch",
        status: 503,
        code: "database_schema_mismatch",
        detail: "migration required",
      }),
    }),
  );
  await page.reload();
  await expect(page.getByTestId("query-calm")).toBeVisible();
  await expect(page.getByTestId("query-calm")).toHaveAttribute("role", "status");
  await expect(page.getByRole("alert")).toHaveCount(0);
});

test("overview reads active alerts once per refresh for the bell, the page and the analysis tile together", async ({
  page,
}) => {
  let alertReads = 0;
  let activePayload = gw1AnalysisLaggingAlerts;

  await playBack(
    page,
    {
      ...reported,
      "/modules": gw1AnalysisModules,
    },
    { ticking: true },
  );
  await page.route("**/api/v1/alerts*", async (route) => {
    alertReads += 1;
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(activePayload),
    });
  });

  await page.goto("/");
  await expect(page.getByTestId("notifications-badge")).toHaveText("1");
  await expect(page.getByTestId("overview-alerts")).toBeVisible();
  const analysisTile = page.getByTestId("tile-analysis");
  await expect(analysisTile).toHaveAttribute("data-tile-state", "warning");
  await expect(analysisTile).toContainText("Lagging");
  await page.waitForTimeout(250);
  expect(alertReads).toBe(1);

  // One 30 s refresh updates bell, strip, and Analysis tile from a single GET /alerts read.
  activePayload = gw1AnalysisStalledAlerts;
  const beforeRefresh = alertReads;
  await page.clock.runFor(30_000);
  await expect(analysisTile).toContainText("Stalled");
  await expect(page.getByTestId("notifications-badge")).toHaveText("1");
  await expect(page.getByTestId("overview-alerts")).toBeVisible();
  await page.waitForTimeout(250);
  expect(alertReads - beforeRefresh).toBe(1);
});

test("sound classes in latest detections stay upright before and after visiting Discover", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  let releaseGryllus = () => {};
  const holdGryllus = new Promise<void>((resolve) => {
    releaseGryllus = resolve;
  });
  await playBack(page);
  await page.route("**/api/v1/species/gryllus-campestris", async (route) => {
    await holdGryllus;
    await route.fallback();
  });
  await page.goto("/?range=season");
  const latest = page.getByTestId("latest-detections");
  const rows = latest.getByRole("button");
  await expect(rows.first()).toBeVisible();

  // Before /species/gryllus-campestris answers and before any Discover visit,
  // sound classes are upright (never italicized as Latin scientific names).
  const soundNames = ["Engine", "Human voice", "Power tools"];
  const initialItalic = await latest.locator(".italic").allTextContents();
  for (const name of soundNames) {
    expect(initialItalic.map((text) => text.trim())).not.toContain(name);
  }

  // Once the API answers with category="insect", the already-drawn row turns italic reactively.
  releaseGryllus();
  await expect(latest.locator(".italic", { hasText: "Gryllus campestris" })).toBeVisible();
  const resolvedItalic = await latest.locator(".italic").allTextContents();
  for (const name of soundNames) {
    expect(resolvedItalic.map((text) => text.trim())).not.toContain(name);
  }

  // After visiting Discover and returning to Overview, sound classes stay upright.
  const nav = page.getByTestId(phone ? "tab-bar" : "menu");
  await nav.getByRole("link", { name: "Discover" }).click();
  await expect(page).toHaveURL(/\/discover\?/);
  await expect(page.getByTestId("discover-detections").getByRole("button").first()).toBeVisible();
  await nav.getByRole("link", { name: phone ? "Today" : "Overview" }).click();
  await expect(latest.getByRole("button").first()).toBeVisible();
  await expect(latest.locator(".italic", { hasText: "Gryllus campestris" })).toBeVisible();
  const afterItalic = await latest.locator(".italic").allTextContents();
  for (const name of soundNames) {
    expect(afterItalic.map((text) => text.trim())).not.toContain(name);
  }
});

test("inspector details opened from Overview keep sound classes upright and italicize scientific-only species", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await playBack(page);
  await page.goto("/?range=season");
  const latest = page.getByTestId("latest-detections");
  const soundRow = latest
    .getByRole("button")
    .filter({ hasText: /Engine|Human voice|Power tools/ })
    .first();
  await soundRow.click();
  const sheet = details(page, phone).getByTestId("detection-details");
  const heading = sheet.locator("h3");
  await expect(heading).toBeVisible();
  await expect(heading).not.toHaveClass(/\bitalic\b/);

  if (phone) {
    await details(page, true).getByRole("button", { name: "Close" }).click();
    await expect(details(page, true)).toHaveCount(0);
  }

  await latest.getByRole("button").filter({ hasText: "Engine" }).first().click();
  await expect(heading).toHaveText("Engine");
  await expect(heading).not.toHaveClass(/\bitalic\b/);

  if (phone) {
    await details(page, true).getByRole("button", { name: "Close" }).click();
    await expect(details(page, true)).toHaveCount(0);
  }

  await latest.getByRole("button").filter({ hasText: "Gryllus campestris" }).first().click();
  await expect(heading).toHaveText("Gryllus campestris");
  await expect(heading).toHaveClass(/\bitalic\b/);
});

test("resolving several one-name detections requests each species once without aborting", async ({
  page,
}) => {
  await playBack(page);
  const template = recorded.detections.season.items[0];
  if (!template) throw new Error("the recording holds no detection");
  const speciesCount = 6;
  const items = Array.from({ length: speciesCount }, (_, index) => ({
    ...template,
    id: `01a2474d-2dff-7f46-9f1c-a94fdfad4${100 + index}`,
    species_id: `insect-${index}`,
    common_name: `Insectus no${index}`,
    scientific_name: `Insectus no${index}`,
  }));
  await page.route("**/api/v1/detections?*", (route) =>
    route.fulfill({ json: { items, next_cursor: null } }),
  );

  let totalRequests = 0;
  let abortedRequests = 0;
  const perSpecies = new Map<string, number>();
  page.on("request", (request) => {
    const match = /\/api\/v1\/species\/(insect-\d+)$/.exec(new URL(request.url()).pathname);
    if (!match?.[1]) return;
    totalRequests += 1;
    perSpecies.set(match[1], (perSpecies.get(match[1]) ?? 0) + 1);
  });
  page.on("requestfailed", (request) => {
    if (/\/api\/v1\/species\/insect-\d+$/.test(new URL(request.url()).pathname)) {
      abortedRequests += 1;
    }
  });

  // Stagger answers so each resolved species arrives while the rest are still in flight.
  await page.route(/\/api\/v1\/species\/insect-\d+$/, async (route) => {
    const id = new URL(route.request().url()).pathname.split("/").pop() ?? "";
    const index = Number(id.split("-")[1] ?? 0);
    await new Promise((resolve) => setTimeout(resolve, 60 + 30 * index));
    await route
      .fulfill({
        json: {
          ...recorded.portrait,
          id,
          common_name: `Insectus no${index}`,
          scientific_name: `Insectus no${index}`,
          category: "insect",
        },
      })
      .catch(() => {});
  });

  await page.goto("/?range=season");
  const latest = page.getByTestId("latest-detections");
  await expect(latest.getByRole("button")).toHaveCount(speciesCount);
  await expect(latest.locator("span.italic")).toHaveCount(speciesCount);

  expect(totalRequests).toBe(speciesCount);
  expect(abortedRequests).toBe(0);
  expect(Array.from(perSpecies.values())).toEqual(Array(speciesCount).fill(1));
});

test("inspector details resolve a species' category even when the row's lookup failed", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  let attempts = 0;
  await playBack(page);
  await page.route("**/api/v1/species/gryllus-campestris", async (route) => {
    attempts += 1;
    if (attempts === 1) {
      await route.fulfill({
        status: 500,
        contentType: "application/problem+json",
        body: JSON.stringify({
          type: "https://docs.silvasonic.de/api/problems#internal_error",
          title: "Internal Server Error",
          status: 500,
          code: "internal_error",
        }),
      });
      return;
    }
    await route.fallback();
  });

  const firstFailed = page.waitForResponse(
    (response) =>
      new URL(response.url()).pathname === "/api/v1/species/gryllus-campestris" &&
      response.status() === 500,
  );
  await page.goto("/?range=season");
  await firstFailed;

  const row = page
    .getByTestId("latest-detections")
    .getByRole("button")
    .filter({ hasText: "Gryllus campestris" });
  await expect(row).toBeVisible();
  await expect(row.locator(".italic", { hasText: "Gryllus campestris" })).toHaveCount(0);

  // Opening the details triggers DetectionDetails's own lookup and italicizes the heading.
  const detailsLookup = page.waitForResponse(
    (response) =>
      new URL(response.url()).pathname === "/api/v1/species/gryllus-campestris" &&
      response.status() === 200,
  );
  await row.click();
  await detailsLookup;
  const heading = details(page, phone).getByTestId("detection-details").locator("h3");
  await expect(heading).toHaveText("Gryllus campestris");
  await expect(heading).toHaveClass(/\bitalic\b/);
  expect(attempts).toBe(2);
});
