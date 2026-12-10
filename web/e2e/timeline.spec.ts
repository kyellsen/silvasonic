// Timeline: how much of the range every microphone recorded, the recordings
// as a list with their filters, and a recording in the details with its
// spectrogram and its audio; from the recorded answers of a real station.
import { expect, type Page, test } from "@playwright/test";
import { asked, onPhone, playBack, recorded } from "./api.ts";

const today = recorded.recordings.today.items;
const season = recorded.recordings.season.items;

function rows(page: Page) {
  return page.getByTestId("timeline-recordings").getByRole("button");
}

function details(page: Page, phone: boolean) {
  return page.getByTestId(phone ? "inspector-sheet" : "inspector");
}

function microphoneName(id: string): string {
  return recorded.microphones.items.find((microphone) => microphone.id === id)?.name ?? "";
}

function problem(status: number, code: string) {
  return {
    status,
    contentType: "application/problem+json",
    body: JSON.stringify({
      type: `https://docs.silvasonic.de/api/problems#${code}`,
      title: code,
      status,
      code,
    }),
  };
}

test("the coverage has a row per microphone and a cell per hour, each with its state", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const coverage = recorded.coverage.today;
  const microphones = new Set(coverage.items.map((item) => item.microphone_id));
  const gaps = coverage.items.filter((item) => item.recorded_s > 0 && item.gap_count > 0);
  const none = coverage.items.filter((item) => item.expected_s > 0 && item.recorded_s === 0);
  await playBack(page, { "/stats/recordings/coverage": coverage });
  await page.goto("/timeline");

  const grid = page.getByTestId("coverage-grid");
  await expect(page.getByTestId("coverage-row")).toHaveCount(microphones.size);
  await expect(grid.getByRole("button")).toHaveCount(microphones.size * 24);
  await expect(grid.locator('[data-state="gaps"]')).toHaveCount(gaps.length);
  await expect(grid.locator('[data-state="none"]')).toHaveCount(none.length);

  // A cell is a thing: it opens with its numbers and becomes the range.
  const cell = grid.locator('[data-state="gaps"]').first();
  await expect(cell).toHaveAccessibleName(/Recorded with gaps$/);
  await cell.click();
  const shown = details(page, phone).getByTestId("coverage-details");
  await expect(shown).toContainText("Recorded with gaps");
  await expect(shown).toContainText(microphoneName(gaps[0]?.microphone_id ?? ""));
  await shown.getByRole("button", { name: "Set as range" }).click();
  await expect(page).toHaveURL(/[?&]from=[^&]+&to=[^&]+/);
  await expect(grid.getByRole("button")).toHaveCount(microphones.size);
});

test("the cells of the coverage are reached and selected by key", async ({ page }, testInfo) => {
  test.skip(onPhone(testInfo.project.name), "a phone has no keyboard");
  await playBack(page, { "/stats/recordings/coverage": recorded.coverage.today });
  await page.goto("/timeline");
  const cells = page.getByTestId("coverage-grid").getByRole("button");
  await cells.first().focus();
  await page.keyboard.press("ArrowRight");
  await expect(cells.nth(1)).toBeFocused();
  await page.keyboard.press("ArrowDown");
  await expect(cells.nth(25)).toBeFocused();
  await page.keyboard.press("End");
  await expect(cells.last()).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByTestId("inspector").getByTestId("coverage-details")).toBeVisible();
  await expect(cells.last()).toHaveAttribute("aria-pressed", "true");
});

test("a recording opens with its spectrogram and is heard", async ({ page }, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const recording = today.find((item) => item.sample_rate_hz > 300_000 && item.processed);
  if (!recording) throw new Error("the recording holds no ultrasonic recording");
  await playBack(page);
  await page.goto("/timeline");
  await expect(rows(page)).toHaveCount(today.length);

  // The image is of the raw stream, up to the highest bat calls.
  const image = asked(page, `/recordings/${recording.id}/spectrogram`, {
    stream: "raw",
    max_frequency_hz: "150000",
  });
  await rows(page).nth(today.indexOf(recording)).click();
  await image;
  const shown = details(page, phone).getByTestId("recording-details");
  await expect(shown).toContainText(microphoneName(recording.microphone_id));
  const spectrogram = shown.getByTestId("spectrogram");
  await expect(spectrogram).toHaveAttribute("data-state", "ok");
  await expect(spectrogram).toContainText("dBFS");
  await expect(spectrogram.getByRole("img")).toBeVisible();

  // Heard in the standard format, which a browser can play.
  const audio = asked(page, `/recordings/${recording.id}/audio`, { stream: "processed" });
  await shown.getByRole("button", { name: "Listen" }).click();
  await audio;
  await expect(page.getByTestId("player-bar")).toContainText(
    microphoneName(recording.microphone_id),
  );
  if (!phone) {
    // The keyboard's way to seek: the position is a slider. The recorded
    // answer carries no playable audio, so it stays disabled here.
    await expect(page.getByRole("slider", { name: "Playback position" })).toBeVisible();
  }
});

test("the spectrogram waits for a busy station and says when the audio is gone", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const [first, second] = today;
  if (!first || !second) throw new Error("the recording holds too few recordings");
  await playBack(page);
  let asks = 0;
  await page.route(`**/api/v1/recordings/${first.id}/spectrogram?**`, async (route) => {
    asks += 1;
    if (asks === 1) {
      await route.fulfill({ ...problem(503, "busy"), headers: { "Retry-After": "1" } });
    } else {
      await route.fallback();
    }
  });
  await page.route(`**/api/v1/recordings/${second.id}/spectrogram?**`, (route) =>
    route.fulfill(problem(410, "media_unavailable")),
  );
  await page.goto("/timeline");

  await rows(page).first().click();
  const spectrogram = page.getByTestId("recording-details").getByTestId("spectrogram");
  await expect(spectrogram).toHaveAttribute("data-state", "busy");
  await expect(spectrogram).toHaveAttribute("data-state", "ok");
  expect(asks).toBe(2);

  if (phone) {
    // The sheet lies over the list: it closes before the next row is chosen.
    await page.getByTestId("inspector-sheet").getByRole("button", { name: "Close" }).click();
    await expect(page.getByTestId("inspector-sheet")).toHaveCount(0);
  }
  await rows(page).nth(1).click();
  await expect(spectrogram).toHaveAttribute("data-state", "gone");
});

test("the filters are in the address and in the request, and survive a reload", async ({
  page,
}) => {
  const found = season.filter((item) => item.detection_count > 0);
  const microphone = found[0]?.microphone_id ?? "";
  await playBack(page);
  await page.goto("/timeline?range=season");
  await expect(rows(page)).toHaveCount(season.length);

  let request = asked(page, "/recordings", { has_detections: "true" });
  await page.getByTestId("filter-detections").check();
  await request;
  await expect(page).toHaveURL(/[?&]detections=1\b/);
  await expect(rows(page)).toHaveCount(found.length);

  request = asked(page, "/recordings", { has_detections: "true", microphone_id: microphone });
  await page.getByTestId("filter-microphone").selectOption(microphone);
  await request;

  request = asked(page, "/recordings", { microphone_id: microphone, sort: "started_at" });
  await page.getByTestId("filter-sort").selectOption("oldest");
  await request;

  await page.reload();
  await expect(page.getByTestId("filter-detections")).toBeChecked();
  await expect(page.getByTestId("filter-microphone")).toHaveValue(microphone);
  await expect(page.getByTestId("filter-sort")).toHaveValue("oldest");
  await expect(rows(page)).toHaveCount(
    found.filter((item) => item.microphone_id === microphone).length,
  );

  // The order is no filter: resetting keeps it.
  await page.getByRole("link", { name: "Reset filters" }).click();
  await expect(page).toHaveURL(/\/timeline\?range=season&sort=oldest$/);
  await expect(rows(page)).toHaveCount(season.length);
});

test("a range without recordings says so", async ({ page }) => {
  await playBack(page);
  await page.goto("/timeline?range=7d");
  await expect(page.getByTestId("timeline-none")).toHaveText("No recordings in this range.");
  await expect(page.getByRole("link", { name: "Reset filters" })).toHaveCount(0);
  // The station this was recorded from does not answer the coverage yet.
  await expect(page.getByText("Recording gaps are not reported yet")).toBeVisible();
});

test("a recording with ultrasonic activity is marked and found by its filter", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const [model] = today;
  if (!model) throw new Error("the recording holds no recording");
  // Staged: the recorded station has no bat analysis yet. The trigger fired,
  // and the model named no species.
  const active = {
    ...model,
    analysis: {
      ...model.analysis,
      bats: {
        state: "done" as const,
        reason: null,
        finished_at: model.started_at,
        detection_count: 0,
        activity: true,
      },
    },
  };
  await playBack(page, {
    "/recordings": { items: [active, ...today.slice(1)], next_cursor: null },
  });
  await page.goto("/timeline");
  await expect(rows(page)).toHaveCount(today.length);
  await expect(rows(page).first().getByTestId("recording-ultrasound")).toHaveText("Ultrasound");
  await expect(page.getByTestId("recording-ultrasound")).toHaveCount(1);

  const request = asked(page, "/recordings", { activity: "bats" });
  await page.getByTestId("filter-ultrasound").check();
  await request;
  await expect(page).toHaveURL(/[?&]activity=bats\b/);

  await rows(page).first().click();
  const shown = details(page, phone).getByTestId("recording-details");
  await expect(shown).toContainText("BatDetect trigger");
  await expect(shown).toContainText("Fired");
});

test("duration and recording state filters are URL-synced and narrow recordings", async ({
  page,
}) => {
  const shortCount = today.filter((item) => item.duration_s < 10).length;
  const standardCount = today.filter(
    (item) => item.duration_s >= 10 && item.duration_s <= 30,
  ).length;
  expect(shortCount).toBeGreaterThan(0);
  expect(standardCount).toBeGreaterThan(0);

  await playBack(page);
  await page.goto("/timeline");
  await expect(rows(page)).toHaveCount(today.length);

  // Duration filter narrows client-side and stays in the URL
  await page.getByTestId("filter-duration").selectOption("short");
  await expect(page).toHaveURL(/[?&]duration=short\b/);
  await expect(rows(page)).toHaveCount(shortCount);

  await page.reload();
  await expect(page.getByTestId("filter-duration")).toHaveValue("short");
  await expect(rows(page)).toHaveCount(shortCount);

  // Recording state filter sends the matching query parameter to GET /recordings
  let request = asked(page, "/recordings", { uploaded: "true" });
  await page.getByTestId("filter-state").selectOption("uploaded");
  await request;
  await expect(page).toHaveURL(/[?&]state=uploaded\b/);

  request = asked(page, "/recordings", { deleted: "only" });
  await page.getByTestId("filter-state").selectOption("deleted");
  await request;
  await expect(page).toHaveURL(/[?&]state=deleted\b/);

  request = asked(page, "/recordings", { clock_synced: "false" });
  await page.getByTestId("filter-state").selectOption("unsynced");
  await request;
  await expect(page).toHaveURL(/[?&]state=unsynced\b/);

  // Reset filters clears duration and state
  await page.getByRole("link", { name: "Reset filters" }).click();
  await expect(page).toHaveURL(/\/timeline$/);
  await expect(page.getByTestId("filter-duration")).toHaveValue("");
  await expect(page.getByTestId("filter-state")).toHaveValue("all");
  await expect(rows(page)).toHaveCount(today.length);
});

test("duration filter keeps pagination reachable when the first page has no matches", async ({
  page,
}) => {
  const [template] = today;
  if (!template) throw new Error("the recording holds no recording");

  const page1 = Array.from({ length: 50 }, (_, index) => ({
    ...template,
    id: `00000000-0000-4000-8000-${String(index + 1).padStart(12, "0")}`,
    duration_s: 10,
  }));
  const shortMatch = {
    ...template,
    id: "00000000-0000-4000-8000-000000000099",
    duration_s: 4,
  };

  await playBack(page);
  await page.route("**/api/v1/recordings**", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname !== "/api/v1/recordings") {
      await route.fallback();
      return;
    }
    const cursor = url.searchParams.get("cursor");
    const body =
      cursor === "page-2"
        ? { items: [shortMatch], next_cursor: null }
        : { items: page1, next_cursor: "page-2" };
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(body),
    });
  });

  await page.goto("/timeline");
  await expect(rows(page)).toHaveCount(50);

  // None of the 50 10-second recordings match "short", but page-2 is still reachable.
  await page.getByTestId("filter-duration").selectOption("short");
  await expect(page.getByTestId("timeline-none")).toBeVisible();
  const more = page.getByRole("button", { name: "Show more" });
  await expect(more).toBeVisible();
  await expect(more).toBeEnabled();

  await more.click();
  await expect(rows(page)).toHaveCount(1);
  await expect(page.getByTestId("timeline-none")).toHaveCount(0);
});

test("duration filter footer reports how many recordings were checked across pages with no matches", async ({
  page,
}) => {
  const [template] = today;
  if (!template) throw new Error("the recording holds no recording");

  const makePage = (offset: number) =>
    Array.from({ length: 50 }, (_, index) => ({
      ...template,
      id: `00000000-0000-4000-8000-${String(offset + index + 1).padStart(12, "0")}`,
      duration_s: 10,
    }));
  const page1 = makePage(0);
  const page2 = makePage(50);
  const shortMatch = {
    ...template,
    id: "00000000-0000-4000-8000-000000000101",
    duration_s: 4,
  };

  await playBack(page);
  await page.route("**/api/v1/recordings**", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname !== "/api/v1/recordings") {
      await route.fallback();
      return;
    }
    const cursor = url.searchParams.get("cursor");
    const body =
      cursor === "page-2"
        ? { items: page2, next_cursor: "page-3" }
        : cursor === "page-3"
          ? { items: [shortMatch], next_cursor: null }
          : { items: page1, next_cursor: "page-2" };
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(body),
    });
  });

  await page.goto("/timeline");
  await expect(rows(page)).toHaveCount(50);

  await page.getByTestId("filter-duration").selectOption("short");
  await expect(page.getByTestId("timeline-none")).toBeVisible();
  await expect(page.getByTestId("list-shown")).toHaveText("Shown: 0 (50 checked)");

  const more = page.getByRole("button", { name: "Show more" });
  await more.click();
  await expect(page.getByTestId("timeline-none")).toBeVisible();
  await expect(page.getByTestId("list-shown")).toHaveText("Shown: 0 (100 checked)");
  await expect(more).toBeEnabled();

  await more.click();
  await expect(rows(page)).toHaveCount(1);
  await expect(page.getByTestId("timeline-none")).toHaveCount(0);
  await expect(page.getByTestId("list-shown")).toHaveText("All shown: 1 (101 checked)");

  // Switching to a duration with zero matches across all loaded pages keeps the checked count visible.
  await page.getByTestId("filter-duration").selectOption("long");
  await expect(page.getByTestId("timeline-none")).toBeVisible();
  await expect(page.getByTestId("list-shown")).toHaveText("All shown: 0 (101 checked)");
});
