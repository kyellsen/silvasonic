// The Station pages: identity, microphones, storage with its forecast, from
// the recorded answers of a real station.
import { expect, type Page, test } from "@playwright/test";
import { asked, onPhone, playBack, recorded, type Schemas } from "./api.ts";
import { deleted, reported, syncOff, uploads } from "./reported.ts";

function details(page: Page, phone: boolean) {
  return page.getByTestId(phone ? "inspector-sheet" : "inspector");
}

/** Answers `GET /sync/uploads` from the written attempts, with the filters of the request. */
async function playUploads(page: Page): Promise<void> {
  await page.route("**/api/v1/sync/uploads?**", async (route) => {
    const params = new URL(route.request().url()).searchParams;
    const success = params.get("success");
    const recording = params.get("recording_id");
    const items = uploads.filter(
      (upload) =>
        (success === null || String(upload.success) === success) &&
        (recording === null || upload.recording_id === recording),
    );
    await route.fulfill({ json: { items, next_cursor: null } });
  });
}

test("names the station and lists its microphones", async ({ page }) => {
  await playBack(page);
  await page.goto("/station");
  const line = page.getByTestId("station-identity-line");
  await expect(line).toContainText(recorded.station.name);
  await expect(line).toContainText(recorded.station.software.version);
  const cards = page.getByTestId("microphone-card");
  await expect(cards).toHaveCount(recorded.microphones.items.length);
  for (const [index, microphone] of recorded.microphones.items.entries()) {
    await expect(cards.nth(index)).toContainText(microphone.name);
    // The API knows no live state yet and says so; the card does not guess.
    await expect(cards.nth(index)).toContainText("State unknown");
  }
});

test("a microphone that reports its state shows it", async ({ page }) => {
  await playBack(page, reported);
  await page.goto("/station");
  const cards = page.getByTestId("microphone-card");
  await expect(cards.nth(0)).toContainText("Recording");
  await expect(cards.nth(1)).toContainText("Recording failed");
});

test("a microphone opens in the details", async ({ page }, testInfo) => {
  await playBack(page);
  await page.goto("/station");
  await page.getByTestId("microphone-card").first().click();
  const shown = page
    .getByTestId(onPhone(testInfo.project.name) ? "inspector-sheet" : "inspector")
    .getByTestId("microphone-details");
  await expect(shown).toBeVisible();
  await expect(shown).toContainText(recorded.microphones.items[0]?.name ?? "");
});

test("a microphone's capture settings show on its card and in the details", async ({
  page,
}, testInfo) => {
  const [first, ...rest] = recorded.microphones.items;
  if (!first) throw new Error("the recording holds no microphone");
  const capture: Schemas["CaptureConfig"] = {
    sample_rate_hz: 384_000,
    channels: 1,
    sample_format: "S16LE",
    segment_duration_s: 15,
    raw_enabled: true,
    processed_enabled: true,
    gain_db: 6,
  };
  await playBack(page, {
    "/microphones": { ...recorded.microphones, items: [{ ...first, capture }, ...rest] },
  });
  await page.goto("/station");
  const card = page.getByTestId("microphone-card").first();
  await expect(card).toContainText("384\u00a0kHz");
  await card.click();
  const shown = details(page, onPhone(testInfo.project.name)).getByTestId("microphone-details");
  const value = (term: string) =>
    shown.locator("dt", { hasText: term }).locator("xpath=following-sibling::dd[1]");
  await expect(value("Sample rate")).toHaveText("384\u00a0kHz");
  await expect(value("Channels")).toHaveText("1");
  await expect(value("Sample format")).toHaveText("S16LE");
  await expect(value("Segment length")).not.toBeEmpty();
  await expect(value("Gain")).toHaveText("6.0 dB");
});

test("storage shows usage, thresholds and the forecast", async ({ page }) => {
  await playBack(page);
  await page.goto("/station");
  await page.getByRole("link", { name: "Storage and Sync" }).click();
  await expect(page).toHaveURL(/\/station\/storage$/);
  const storage = recorded.storage;
  const percent = new Intl.NumberFormat("en", { style: "percent" });
  await expect(page.getByTestId("storage-usage")).toContainText(
    percent.format(storage.used_percent / 100),
  );
  await expect(page.getByTestId("storage-usage")).toContainText(
    percent.format(storage.thresholds.warning_percent / 100),
  );
  // Past a year the forecast gives no count of days.
  const left = storage.days_until_cleanup ?? 0;
  const days = new Intl.NumberFormat("en").format(Math.round(left));
  await expect(page.getByTestId("storage-forecast")).toContainText(
    left > 365 ? "in more than a year" : `${days} days`,
  );
  // The upload state is not served yet.
  await expect(page.locator('main [data-state="unavailable"]')).toContainText(
    "Upload state is not reported yet",
  );
});

test("storage lists clips and the rest only where the station can see them", async ({ page }) => {
  // The recorded station sends no clips: the analyzers' workspaces are not on its filesystem.
  expect(recorded.storage.breakdown.clips_bytes).toBeUndefined();
  await playBack(page);
  await page.goto("/station/storage");
  const usage = page.getByTestId("storage-usage");
  await expect(usage.getByText("Raw recordings")).toBeVisible();
  await expect(usage.getByText("Clips")).toHaveCount(0);
  await expect(usage.getByText("Other", { exact: true })).toHaveCount(0);

  // A station that sees them sends both.
  const breakdown = {
    ...recorded.storage.breakdown,
    clips_bytes: 2_500_000_000,
    other_bytes: 4_000_000_000,
  };
  await page.route("**/api/v1/storage", (route) =>
    route.fulfill({ json: { ...recorded.storage, breakdown } }),
  );
  await page.reload();
  const term = (name: string) =>
    usage
      .locator("dt", { hasText: new RegExp(`^${name}$`) })
      .locator("xpath=following-sibling::dd[1]");
  await expect(term("Clips")).toHaveText("2.5 GB");
  await expect(term("Other")).toHaveText("4.0 GB");
});

test("storage measures what is used against the space the station can write", async ({ page }) => {
  // Root's reserve is in the filesystem's size but no service can write it:
  // 400 GB used and 100 GB free are 80 % of 500 GB, not "of 600 GB".
  await playBack(page, {
    "/storage": {
      ...recorded.storage,
      total_bytes: 600_000_000_000,
      used_bytes: 400_000_000_000,
      free_bytes: 100_000_000_000,
      used_percent: 80,
      retention_level: "critical",
    },
  });
  await page.goto("/station/storage");
  const usage = page.getByTestId("storage-usage");
  await expect(usage).toContainText("80%");
  await expect(usage).toContainText("400\u00a0GB of 500\u00a0GB · 100\u00a0GB free");
  await expect(usage).not.toContainText("600\u00a0GB");
  await expect(usage.getByRole("meter")).toHaveAttribute("aria-valuenow", "80");
});

test("storage the station does not give again stays, as of when it came", async ({ page }) => {
  await playBack(page, {}, { ticking: true });
  await page.goto("/station/storage");
  const forecast = page.getByTestId("storage-forecast");
  await expect(forecast).toBeVisible();
  await expect(page.getByTestId("query-stale")).toHaveCount(0);

  const storage = (url: URL) => url.pathname === "/api/v1/storage";
  await page.route(storage, (route) =>
    route.fulfill({
      status: 500,
      contentType: "application/problem+json",
      body: JSON.stringify({
        type: "about:blank",
        title: "Internal Server Error",
        status: 500,
        code: "internal_error",
      }),
    }),
  );
  await page.clock.runFor(30_000);
  // Usage and forecast both stay readable, each under the quiet line.
  const stale = page.getByTestId("query-stale");
  await expect(stale).toHaveCount(2);
  for (const line of await stale.all()) {
    await expect(line).toHaveText(
      /^\s*As of 07:50\sPM · The station ran into an internal error\.$/,
    );
  }
  await expect(forecast).toBeVisible();
  await expect(page.getByTestId("storage-usage")).toBeVisible();

  // A 4xx is the server's word on this read: it replaces the data as before.
  await page.unroute(storage);
  await page.route(storage, (route) =>
    route.fulfill({
      status: 404,
      contentType: "application/problem+json",
      body: JSON.stringify({
        type: "about:blank",
        title: "Not Found",
        status: 404,
        code: "not_found",
      }),
    }),
  );
  await page.clock.runFor(30_000);
  await expect(stale).toHaveCount(0);
  await expect(forecast).toHaveCount(0);
});

/** Answers a path with whatever `answer()` holds at the time; `"away"` is no answer at all. */
async function playVarying(page: Page, path: string, answer: () => unknown): Promise<void> {
  await page.route(
    (url) => url.pathname === `/api/v1${path}`,
    (route) => {
      const body = answer();
      return body === "away"
        ? route.abort()
        : route.fulfill({
            status: 200,
            contentType: "application/json",
            body: JSON.stringify(body),
          });
    },
  );
}

/** The recorded microphones, each with the recording state given. */
function microphonesIn(state: "recording" | "failed", items = recorded.microphones.items) {
  return {
    ...recorded.microphones,
    items: items.map((microphone) => ({
      ...microphone,
      recording: { ...microphone.recording, state },
    })),
  };
}

test("a microphone in the details follows the newest list, and is last reported once it is not", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  let microphones: unknown = microphonesIn("recording");
  await playBack(page, reported, { ticking: true });
  await playVarying(page, "/microphones", () => microphones);
  await page.goto("/station");
  await page.getByTestId("microphone-card").first().click();
  const shown = details(page, phone).getByTestId("microphone-details");
  const dot = shown.locator("[data-tone]");
  await expect(shown).toContainText("Recording");
  await expect(dot).toHaveAttribute("data-tone", "success");

  // The newest list, not the one of the moment it was selected.
  microphones = microphonesIn("failed");
  await page.clock.runFor(30_000);
  await expect(shown).toContainText("Recording failed");
  await expect(dot).toHaveAttribute("data-tone", "danger");

  // The list cannot be read again: what it last said, dated, with a hollow dot.
  microphones = "away";
  await page.clock.runFor(30_000);
  await expect(shown.getByTestId("query-stale")).toHaveText(
    /^\s*As of 07:50\sPM · The station does not answer\./,
  );
  await expect(shown).toContainText("Last reported: Recording failed");
  await expect(dot).toHaveAttribute("data-tone", "unknown");

  // A list without it: as last seen, never as the present.
  microphones = microphonesIn("recording", recorded.microphones.items.slice(1));
  await page.clock.runFor(30_000);
  await expect(shown.getByTestId("query-stale")).toHaveCount(0);
  await expect(shown.getByTestId("not-listed")).toHaveText("No longer in the list");
  await expect(shown).toContainText("Last reported: Recording failed");
  await expect(dot).toHaveAttribute("data-tone", "unknown");
});

test("diagnostics and a service in the details are last reported while the status is old", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const status = reported["/station/status"];
  let answer: unknown = status;
  await playBack(page, reported, { ticking: true });
  await playVarying(page, "/station/status", () => answer);
  await page.goto("/station/diagnostics");
  const services = page.getByTestId("services").getByRole("button");
  const indexing = services.filter({ hasText: "Indexing" });
  await expect(indexing).toContainText("Running");
  await indexing.click();
  const shown = details(page, phone).getByTestId("component-details");
  await expect(shown.locator("[data-tone]")).toHaveAttribute("data-tone", "success");

  answer = "away";
  await page.clock.runFor(30_000);
  const main = page.locator("main");
  // System facts and services: one quiet line each, and their states as last reported.
  await expect(main.getByTestId("query-stale")).toHaveCount(2);
  await expect(main).toContainText("Last reported: Degraded");
  await expect(main).toContainText("Last reported: 1 of 2 microphones");
  await expect(indexing).toContainText("Last reported: Running");
  for (const service of await services.all()) {
    await expect(service.locator("[data-tone]")).toHaveAttribute("data-tone", "unknown");
  }
  await expect(shown.getByTestId("query-stale")).toBeVisible();
  await expect(shown).toContainText("Last reported: Running");
  await expect(shown.locator("[data-tone]")).toHaveAttribute("data-tone", "unknown");

  // A status that no longer lists it: as last seen, never as the present.
  answer = { ...status, components: status.components.filter((item) => item.id !== "indexing") };
  await page.clock.runFor(30_000);
  await expect(shown.getByTestId("not-listed")).toHaveText("No longer in the list");
  await expect(shown).toContainText("Last reported: Running");
  await expect(shown.locator("[data-tone]")).toHaveAttribute("data-tone", "unknown");
});

test("the upload card is last reported while the upload state is old", async ({ page }) => {
  let answer: unknown = reported["/sync"];
  await playBack(page, reported, { ticking: true });
  await playUploads(page);
  await playVarying(page, "/sync", () => answer);
  await page.goto("/station/storage");
  const sync = page.getByTestId("sync");
  await expect(sync).toContainText("Up to date");
  await expect(sync.locator("[data-tone]").first()).toHaveAttribute("data-tone", "success");

  answer = "away";
  await page.clock.runFor(30_000);
  await expect(sync).toContainText("Last reported: Up to date");
  await expect(sync.locator("[data-tone]").first()).toHaveAttribute("data-tone", "unknown");
  await expect(page.getByTestId("query-stale")).toHaveText(
    /^\s*As of 07:50\sPM · The station does not answer\./,
  );
});

test("diagnostics hold the identity of the station", async ({ page }) => {
  await playBack(page);
  await page.goto("/station/diagnostics");
  const identity = page.getByTestId("station-identity");
  await expect(identity).toContainText(recorded.station.id);
  await expect(identity).toContainText(recorded.station.timezone ?? "Not set");
  await expect(identity).toContainText(recorded.station.hardware?.architecture ?? "");
});

test("the upload shows its state, its queue and its target", async ({ page }) => {
  await playBack(page, reported);
  await playUploads(page);
  await page.goto("/station/storage");
  const sync = page.getByTestId("sync");
  await expect(sync).toHaveAttribute("data-target", "set");
  await expect(sync).toContainText("Up to date");
  await expect(sync).toContainText("WebDAV");
  await expect(sync).toContainText("https://archive.example.org/remote.php/dav");
  await expect(sync).toContainText("connection timed out");
  // The last success is newer than the last attempt that did not reach the target.
  await expect(sync).not.toContainText("Target not reached");
});

test("the upload shows its budget, and the storage what the archive still owes", async ({
  page,
}) => {
  await playBack(page, {
    ...reported,
    "/storage": { ...recorded.storage, held_for_archive_bytes: 340_000_000_000 },
  });
  await playUploads(page);
  await page.goto("/station/storage");
  const budget = page.getByTestId("sync-budget");
  await expect(budget).toContainText("Ahead of pace");
  await expect(budget).toContainText("1.2\u00a0TB of 2.5\u00a0TB");
  await expect(budget).toContainText("800\u00a0GB");
  await expect(budget).toContainText("Oct 1, 2026\u2013Dec 31, 2026");
  await expect(budget).toContainText("Dec 20, 2026");
  await expect(page.getByTestId("storage-usage")).toContainText("Held for the archive");
  await expect(page.getByTestId("storage-usage")).toContainText("340\u00a0GB");
});

test("without an archive there is no budget and nothing held for it", async ({ page }) => {
  await playBack(page, {
    ...reported,
    "/sync": syncOff,
    "/storage": { ...recorded.storage, held_for_archive_bytes: 0 },
  });
  await page.goto("/station/storage");
  await expect(page.getByTestId("sync")).toHaveAttribute("data-target", "off");
  await expect(page.getByTestId("sync-budget")).toHaveCount(0);
  await expect(page.getByTestId("storage-usage")).not.toContainText("Held for the archive");
});

test("an upload that is switched off says so and shows no queue", async ({ page }) => {
  await playBack(page, { ...reported, "/sync": syncOff });
  await playUploads(page);
  await page.goto("/station/storage");
  const sync = page.getByTestId("sync");
  await expect(sync).toHaveAttribute("data-target", "off");
  await expect(sync).toContainText("Upload is switched off");
  await expect(sync).not.toContainText("In the queue");
});

test("upload attempts are listed and filtered, and one opens with the others for its recording", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const failed = uploads.filter((upload) => !upload.success);
  const retried = uploads.filter((upload) => upload.recording_id === failed[0]?.recording_id);
  const recording = recorded.recordings.season.items.find(
    (item) => item.id === failed[0]?.recording_id,
  );
  if (!recording) throw new Error("the written attempts name no recorded recording");
  await playBack(page, { ...reported, [`/recordings/${recording.id}`]: recording });
  await playUploads(page);
  await page.goto("/station/storage");
  const rows = page.getByTestId("uploads").getByRole("button");
  await expect(rows).toHaveCount(uploads.length);

  const request = asked(page, "/sync/uploads", { success: "false" });
  await page.getByTestId("filter-uploads").selectOption("failed");
  await request;
  await expect(page).toHaveURL(/[?&]uploads=failed\b/);
  await expect(rows).toHaveCount(failed.length);
  await page.reload();
  await expect(page.getByTestId("filter-uploads")).toHaveValue("failed");
  await expect(rows).toHaveCount(failed.length);

  let reads = 0;
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname === "/api/v1/sync/uploads" && url.searchParams.has("recording_id")) reads += 1;
  });
  await rows.first().click();
  const shown = details(page, phone).getByTestId("upload-details");
  await expect(shown).toContainText("connection timed out");
  // The attempts of the recording are read once, not again after every answer.
  await page.waitForTimeout(500);
  expect(reads).toBe(1);
  await expect(shown.getByTestId("upload-attempts").getByRole("listitem")).toHaveCount(
    retried.length,
  );
  await shown.getByRole("button", { name: "Show the recording" }).click();
  await expect(details(page, phone).getByTestId("recording-details")).toBeVisible();
});

test("deleted recordings are listed with when and by what, and open as recordings", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await playBack(page);
  await page.route("**/api/v1/recordings?**", async (route) => {
    const params = new URL(route.request().url()).searchParams;
    if (params.get("deleted") !== "only") return route.fallback();
    expect(params.get("sort")).toBe("-deleted_at");
    await route.fulfill({ json: { items: deleted, next_cursor: null } });
  });
  await page.goto("/station/storage");
  const rows = page.getByTestId("deleted-recordings").getByRole("button");
  await expect(rows).toHaveCount(deleted.length);
  await expect(rows.first()).toContainText("Clean-up");
  await rows.first().click();
  const shown = details(page, phone).getByTestId("recording-details");
  await expect(shown).toContainText("Audio deleted");
  await expect(shown.getByRole("button", { name: "Listen" })).toHaveCount(0);
});

test("a recording whose audio the station found missing says so, not that it was deleted", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const [first, ...rest] = deleted;
  if (!first) throw new Error("no deleted recording to change");
  const missing = { ...first, deletion_reason: "missing" as const };
  await playBack(page);
  await page.route("**/api/v1/recordings?**", async (route) => {
    const params = new URL(route.request().url()).searchParams;
    if (params.get("deleted") !== "only") return route.fallback();
    await route.fulfill({ json: { items: [missing, ...rest], next_cursor: null } });
  });
  await page.goto("/station/storage");
  const rows = page.getByTestId("deleted-recordings").getByRole("button");
  await expect(rows.first()).toContainText("Missing on disk");
  await rows.first().click();
  const shown = details(page, phone).getByTestId("recording-details");
  await expect(shown).toContainText("Audio missing");
  await expect(shown).not.toContainText("Audio deleted");
  await expect(shown).toContainText("Found missing on");
  await expect(shown).not.toContainText("Deleted by");
  await expect(shown.getByRole("button", { name: "Listen" })).toHaveCount(0);
});

test("a station that has deleted nothing says so", async ({ page }) => {
  await playBack(page);
  await page.goto("/station/storage");
  await expect(page.getByTestId("deleted-none")).toHaveText(
    "The station has deleted no recording yet.",
  );
});

test("diagnostics name the services, and a service opens with what it reports", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const [first] = recorded.microphones.items;
  await playBack(page, reported);
  await page.goto("/station/diagnostics");
  const services = page.getByTestId("services").getByRole("button");
  await expect(services).toHaveCount(4);
  await expect(services.first()).toContainText(`Capture · ${first?.name ?? ""}`);
  await expect(services.first()).toContainText("Running");
  const birdnet = services.filter({ hasText: "BirdNET" });
  await expect(birdnet).toContainText("The station has no location");
  await birdnet.click();
  const shown = details(page, phone).getByTestId("component-details");
  await expect(shown).toContainText("Analysis");
  await expect(shown).toContainText("birdnet");
});

test("diagnostics list the active alerts, each leading to its cause", async ({ page }) => {
  await playBack(page, {
    "/alerts": {
      items: [
        {
          id: "270c9a53-e930-52cb-b2eb-994272c73bfa",
          code: "analysis.stalled",
          severity: "warning",
          state: "active",
          subject: { type: "module", id: "bats" },
          params: { oldest_waiting_at: "2026-12-05T17:50:00Z", last_finished_at: null },
          raised_at: "2026-12-05T18:20:00Z",
        },
        {
          id: "270c9a53-e930-52cb-b2eb-994272c73bfc",
          code: "module.failed",
          severity: "critical",
          state: "active",
          subject: { type: "module", id: "bats" },
          params: { restarts: 3 },
          raised_at: "2026-12-05T18:00:00Z",
        },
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
  await page.goto("/station/diagnostics");
  const alerts = page.locator("main").getByTestId("alerts");
  const items = alerts.getByRole("listitem");
  await expect(items).toHaveCount(3);
  await expect(items.first()).toContainText("An analysis has stopped finishing recordings");
  await expect(items.first()).toContainText("BatDetect · oldest recorded 1 hr. ago");
  await expect(items.first()).toContainText("restarting it helps");
  // A code the app has no words for yet: the code and what the API sent with it.
  await expect(items.nth(1)).toContainText("module.failed");
  await expect(items.nth(1)).toContainText("module bats · restarts: 3");
  await expect(items.nth(1).getByRole("link")).toHaveCount(0);
  await alerts.getByRole("link", { name: /Storage is filling up/ }).click();
  await expect(page).toHaveURL(/\/station\/storage$/);
});

test("diagnostics say when the station lists no alert", async ({ page }) => {
  await playBack(page, { "/alerts": { items: [], next_cursor: null } });
  await page.goto("/station/diagnostics");
  await expect(page.getByTestId("alerts-none")).toBeVisible();
});

test("a busy station is told calmly in the app's words, not the server's", async ({ page }) => {
  await playBack(page);
  await page.route("**/api/v1/alerts?**", (route) =>
    route.fulfill({
      status: 503,
      contentType: "application/problem+json",
      headers: { "Retry-After": "5" },
      body: JSON.stringify({ title: "Service Unavailable", status: 503, code: "busy" }),
    }),
  );
  await page.goto("/station/diagnostics");
  const card = page.locator("main").getByTestId("query-busy").first();
  await expect(card).toHaveText("The station is busy for a moment. The page asks again by itself.");
  await expect(card).not.toContainText("Service Unavailable");
  // Busy for a moment is not a fault: no alert and no danger colour.
  await expect(page.locator('main [role="alert"]')).toHaveCount(0);
});

const MODULE = {
  category: "analysis",
  available: true,
  message: null,
  updated_at: "2026-12-05T08:00:00Z",
};

test("modules the station does not give again are what it last reported, none in green", async ({
  page,
}) => {
  await playBack(
    page,
    {
      "/modules": {
        items: [{ ...MODULE, id: "birdnet", enabled: true, state: "running", activity: {} }],
        next_cursor: null,
      },
    },
    { ticking: true },
  );
  await page.goto("/station/modules");
  const birdnet = page.locator('[data-module="birdnet"]');
  await expect(birdnet.getByTestId("module-state")).toHaveText("Running");
  await expect(birdnet.locator("[data-tone]")).toHaveAttribute("data-tone", "success");

  await page.route(
    (url) => url.pathname === "/api/v1/modules",
    (route) => route.abort(),
  );
  await page.clock.runFor(30_000);
  await expect(page.getByTestId("query-stale")).toHaveText(
    /^\s*As of 07:50\sPM · The station does not answer\. The page tries again by itself\.$/,
  );
  await expect(birdnet.getByTestId("module-state")).toHaveText("Last reported: Running");
  await expect(birdnet.locator("[data-tone]")).toHaveAttribute("data-tone", "unknown");
});

test("modules show whether they are wanted, their state and what they do", async ({ page }) => {
  await playBack(page, {
    "/modules": {
      items: [
        {
          ...MODULE,
          id: "birdnet",
          enabled: true,
          state: "running",
          activity: {
            pending_count: 1385,
            processed_count: 240,
            error_count: 0,
            average_duration_ms: 850,
            last_activity_at: "2026-12-05T18:20:00Z",
            model_version: "2.4",
          },
        },
        { ...MODULE, id: "bats", enabled: false, state: "disabled", activity: {} },
        {
          ...MODULE,
          id: "cloud_sync",
          category: "sync",
          enabled: true,
          state: "rebooting",
          message: "no_heartbeat",
          activity: {},
        },
        {
          ...MODULE,
          id: "weather",
          category: "environment",
          available: false,
          enabled: false,
          state: "unavailable",
          activity: {},
        },
      ],
      next_cursor: null,
    },
  });
  await page.goto("/station/modules");
  const modules = page.getByTestId("module");
  await expect(modules).toHaveCount(4);
  const birdnet = page.locator('[data-module="birdnet"]');
  await expect(birdnet.getByTestId("module-state")).toHaveText("Running");
  await expect(birdnet).toContainText("1,385");
  await expect(birdnet).toContainText("850 ms");
  await expect(birdnet).toContainText("2.4");
  await expect(page.locator('[data-module="bats"]').getByTestId("module-state")).toHaveText(
    "Switched off",
  );
  // A state the app does not know yet shows as the station sends it.
  const upload = page.locator('[data-module="cloud_sync"]');
  await expect(upload.getByTestId("module-state")).toHaveText("rebooting");
  await expect(upload).toContainText("sends no heartbeat");
  await expect(page.locator('[data-module="weather"]')).toContainText(
    "This station cannot run this module.",
  );
  // The recorded station takes no changes: no switch, and one sentence says so.
  await expect(page.locator("main").getByRole("switch")).toHaveCount(0);
  await expect(page.getByTestId("modules-read-only")).toContainText("can only be read");
});

const BATS = { ...MODULE, id: "bats", enabled: false, state: "disabled", activity: {} };

test("a module is switched where the station takes changes, and shows what the API answers", async ({
  page,
}) => {
  const requests: unknown[] = [];
  await playBack(page, {
    "/info": { ...recorded.info, writes_enabled: true },
    "/modules": { items: [BATS], next_cursor: null },
  });
  await page.route("**/api/v1/modules/bats", async (route) => {
    requests.push({
      method: route.request().method(),
      type: route.request().headers()["content-type"],
      body: route.request().postDataJSON(),
    });
    // Switched on, but not running yet: the card shows this, not "Running".
    await route.fulfill({ json: { ...BATS, enabled: true, state: "starting" } });
  });
  await page.goto("/station/modules");
  await expect(page.getByTestId("modules-read-only")).toHaveCount(0);
  const toggle = page.getByRole("switch", { name: "Run this module" });
  await expect(toggle).not.toBeChecked();
  await toggle.click();
  await expect(toggle).toBeChecked();
  const bats = page.locator('[data-module="bats"]');
  await expect(bats.getByTestId("module-state")).toHaveText("Starting");
  expect(requests).toEqual([
    { method: "PATCH", type: "application/merge-patch+json", body: { enabled: true } },
  ]);
});

test("a busy station database means try again, and the switch stays as it was", async ({
  page,
}) => {
  await playBack(page, {
    "/info": { ...recorded.info, writes_enabled: true },
    "/modules": { items: [BATS], next_cursor: null },
  });
  await page.route("**/api/v1/modules/bats", (route) =>
    route.fulfill({
      status: 503,
      contentType: "application/problem+json",
      headers: { "Retry-After": "2" },
      body: JSON.stringify({ title: "Service Unavailable", status: 503, code: "database_busy" }),
    }),
  );
  await page.goto("/station/modules");
  const toggle = page.getByRole("switch", { name: "Run this module" });
  await toggle.click();
  await expect(page.getByTestId("module-notice")).toHaveText(
    "The station's database is busy; try again in a moment.",
  );
  await expect(toggle).not.toBeChecked();
  await expect(page.locator('main [role="alert"]')).toHaveCount(0);
});

/** Answers a switch of `id` with a 409 problem of `code`. */
async function refuse(page: Page, id: string, code: string): Promise<void> {
  await page.route(`**/api/v1/modules/${id}`, (route) =>
    route.fulfill({
      status: 409,
      contentType: "application/problem+json",
      body: JSON.stringify({ title: "Conflict", status: 409, code }),
    }),
  );
}

test("a refused switch is a calm notice: a module the station cannot run", async ({ page }) => {
  await playBack(page, {
    "/info": { ...recorded.info, writes_enabled: true },
    "/modules": { items: [BATS], next_cursor: null },
  });
  await refuse(page, "bats", "module_unavailable");
  await page.goto("/station/modules");
  const toggle = page.getByRole("switch", { name: "Run this module" });
  await toggle.click();
  await expect(page.getByTestId("module-notice")).toHaveText("This station cannot run the module.");
  await expect(toggle).not.toBeChecked();
  await expect(page.locator('main [role="alert"]')).toHaveCount(0);
});

test("a refused switch is a calm notice: Upload without a target", async ({ page }) => {
  const upload = { ...BATS, id: "cloud_sync", category: "sync" };
  await playBack(page, {
    "/info": { ...recorded.info, writes_enabled: true },
    "/modules": { items: [upload], next_cursor: null },
  });
  await refuse(page, "cloud_sync", "conflict");
  await page.goto("/station/modules");
  const toggle = page.getByRole("switch", { name: "Run this module" });
  await toggle.click();
  await expect(page.getByTestId("module-notice")).toHaveText(
    "Upload needs a target before it can be switched on.",
  );
  await expect(toggle).not.toBeChecked();
  await expect(page.locator('main [role="alert"]')).toHaveCount(0);
});

test("a database of another schema version is told calmly, not as an alarm", async ({ page }) => {
  await playBack(page);
  await page.route("**/api/v1/modules", (route) =>
    route.fulfill({
      status: 503,
      contentType: "application/problem+json",
      body: JSON.stringify({
        title: "Service Unavailable",
        status: 503,
        code: "database_schema_mismatch",
      }),
    }),
  );
  await page.goto("/station/modules");
  await expect(page.getByTestId("query-calm")).toContainText(
    "The station's database and its software differ in version.",
  );
  await expect(page.locator('main [role="alert"]')).toHaveCount(0);
});

test("the current station tab is in view, on a phone too", async ({ page }) => {
  await playBack(page);
  await page.goto("/station/modules");
  const tabs = page.getByRole("navigation", { name: "Station" });
  await expect(tabs.getByRole("link", { name: "Modules" })).toBeInViewport({ ratio: 1 });
});

test("the modules page says when the station does not list its modules", async ({ page }) => {
  await playBack(page);
  await page.goto("/station/modules");
  await expect(page.locator("main")).toContainText("The station does not list its modules yet");
});

test("a microphone can be renamed, switched and enrolled when writes are enabled", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const [first] = recorded.microphones.items;
  if (!first) throw new Error("the recording holds no microphone");

  let current: Schemas["Microphone"] = {
    ...first,
    name: "Meadow",
    enabled: false,
    enrollment_state: "pending",
    profile_slug: "ultramic-384k",
  };
  let etag = '"m1"';
  const sent: Array<{
    body: unknown;
    ifMatch: string | null;
    csrf: string | null;
    contentType: string | null;
  }> = [];

  await playBack(page, {
    "/info": { ...recorded.info, writes_enabled: true },
    "/microphones": { ...recorded.microphones, items: [current] },
    "/microphone-profiles": {
      items: [
        {
          slug: "ultramic-384k",
          name: "UltraMic 384K",
          audio: { sample_rate_hz: 384000, channels: 1, sample_format: "S16LE" },
        },
        {
          slug: "audiomoth-48k",
          name: "AudioMoth 48K",
          audio: { sample_rate_hz: 48000, channels: 1, sample_format: "S16LE" },
        },
      ],
      next_cursor: null,
    },
  });

  await page.route(`**/api/v1/microphones/${first.id}`, async (route) => {
    const req = route.request();
    if (req.method() === "PATCH") {
      const body = req.postDataJSON() as Record<string, unknown>;
      sent.push({
        body,
        ifMatch: req.headers()["if-match"] ?? null,
        csrf: req.headers()["x-silvasonic-csrf"] ?? null,
        contentType: req.headers()["content-type"] ?? null,
      });
      if (body.profile_slug === "audiomoth-48k") {
        await route.fulfill({
          status: 409,
          contentType: "application/problem+json",
          body: JSON.stringify({
            title: "Conflict",
            status: 409,
            code: "profile_assigned",
          }),
        });
        return;
      }
      current = { ...current, ...body } as Schemas["Microphone"];
      etag = '"m2"';
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: { ETag: etag },
      body: JSON.stringify(current),
    });
  });

  await page.goto("/station");
  await page.getByTestId("microphone-card").first().click();
  const shown = details(page, phone).getByTestId("microphone-details");
  const form = shown.getByTestId("microphone-form");
  await expect(form).toBeVisible();
  await expect(form.getByTestId("microphone-save")).toBeDisabled();

  await form.getByTestId("microphone-name").fill("Pond East");
  await form.getByTestId("microphone-enabled").check();
  await form.getByTestId("microphone-enrollment").selectOption("enrolled");
  await form.getByTestId("microphone-save").click();

  await expect(form.getByTestId("microphone-notice")).toHaveText("Saved.");
  await expect(shown).toContainText("Pond East");

  // Profile change on an active enrolled microphone asks first, then surfaces 409 calmly
  await form.getByTestId("microphone-profile").selectOption("audiomoth-48k");
  await form.getByTestId("microphone-save").click();
  const dialog = page.getByTestId("confirm");
  await expect(dialog).toBeVisible();
  await expect(dialog.getByTestId("confirm-action")).toBeEnabled();
  await dialog.getByTestId("confirm-action").click();
  await expect(form.getByTestId("microphone-notice")).toContainText("first recording");

  expect(sent[0]).toEqual({
    body: { name: "Pond East", enabled: true, enrollment_state: "enrolled" },
    ifMatch: '"m1"',
    csrf: "1",
    contentType: "application/merge-patch+json",
  });
});

test("microphone edit controls stay hidden while writes are disabled", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await playBack(page, { "/info": { ...recorded.info, writes_enabled: false } });
  await page.goto("/station");
  await page.getByTestId("microphone-card").first().click();
  const shown = details(page, phone).getByTestId("microphone-details");
  await expect(shown).toBeVisible();
  await expect(shown.getByTestId("microphone-form")).toHaveCount(0);
});

test("stopping or changing an active microphone asks for confirmation before patching", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const [first] = recorded.microphones.items;
  if (!first) throw new Error("the recording holds no microphone");

  let current: Schemas["Microphone"] = {
    ...first,
    name: "Meadow",
    enabled: true,
    enrollment_state: "enrolled",
    profile_slug: "ultramic-384k",
    recording: { state: "recording" },
  };
  let revision = 1;
  const patches: Array<Record<string, unknown>> = [];

  await playBack(page, {
    "/info": { ...recorded.info, writes_enabled: true },
    "/microphones": { ...recorded.microphones, items: [current] },
    "/microphone-profiles": {
      items: [
        {
          slug: "ultramic-384k",
          name: "UltraMic 384K",
          audio: { sample_rate_hz: 384000, channels: 1, sample_format: "S16LE" },
        },
        {
          slug: "audiomoth-48k",
          name: "AudioMoth 48K",
          audio: { sample_rate_hz: 48000, channels: 1, sample_format: "S16LE" },
        },
      ],
      next_cursor: null,
    },
  });

  await page.route(`**/api/v1/microphones/${first.id}`, async (route) => {
    const req = route.request();
    if (req.method() === "PATCH") {
      const body = req.postDataJSON() as Record<string, unknown>;
      patches.push(body);
      current = { ...current, ...body } as Schemas["Microphone"];
      revision += 1;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: { ETag: `"m${revision}"` },
      body: JSON.stringify(current),
    });
  });

  await page.goto("/station");
  await page.getByTestId("microphone-card").first().click();
  const form = details(page, phone)
    .getByTestId("microphone-details")
    .getByTestId("microphone-form");
  await expect(form).toBeVisible();

  // (a) Unchecking enabled asks before sending PATCH; Cancel sends nothing, Confirm sends PATCH.
  await form.getByTestId("microphone-enabled").uncheck();
  await form.getByTestId("microphone-save").click();
  const dialog = page.getByTestId("confirm");
  await expect(dialog).toBeVisible();
  expect(patches).toHaveLength(0);
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toHaveCount(0);
  expect(patches).toHaveLength(0);

  await form.getByTestId("microphone-save").click();
  await expect(dialog).toBeVisible();
  await expect(dialog.getByTestId("confirm-action")).toBeEnabled();
  await dialog.getByTestId("confirm-action").click();
  await expect(form.getByTestId("microphone-notice")).toHaveText("Saved.");
  expect(patches).toEqual([{ enabled: false }]);

  // Re-enabling does not stop recording and needs no confirmation.
  await form.getByTestId("microphone-enabled").check();
  await form.getByTestId("microphone-save").click();
  await expect(page.getByTestId("confirm")).toHaveCount(0);
  await expect(form.getByTestId("microphone-notice")).toHaveText("Saved.");
  expect(patches).toHaveLength(2);

  // (b1) Switching enrolment away from enrolled asks before sending PATCH.
  await form.getByTestId("microphone-enrollment").selectOption("pending");
  await form.getByTestId("microphone-save").click();
  await expect(dialog).toBeVisible();
  expect(patches).toHaveLength(2);
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toHaveCount(0);
  expect(patches).toHaveLength(2);

  await form.getByTestId("microphone-save").click();
  await expect(dialog.getByTestId("confirm-action")).toBeEnabled();
  await dialog.getByTestId("confirm-action").click();
  await expect(form.getByTestId("microphone-notice")).toHaveText("Saved.");
  expect(patches).toHaveLength(3);
  expect(patches[2]).toEqual({ enrollment_state: "pending" });

  // Re-enrol so the microphone is active again.
  await form.getByTestId("microphone-enrollment").selectOption("enrolled");
  await form.getByTestId("microphone-save").click();
  await expect(page.getByTestId("confirm")).toHaveCount(0);
  await expect(form.getByTestId("microphone-notice")).toHaveText("Saved.");
  expect(patches).toHaveLength(4);

  // (b2) Changing the profile on an active enrolled microphone asks before sending PATCH.
  await form.getByTestId("microphone-profile").selectOption("audiomoth-48k");
  await form.getByTestId("microphone-save").click();
  await expect(dialog).toBeVisible();
  expect(patches).toHaveLength(4);
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toHaveCount(0);
  expect(patches).toHaveLength(4);

  await form.getByTestId("microphone-save").click();
  await expect(dialog.getByTestId("confirm-action")).toBeEnabled();
  await dialog.getByTestId("confirm-action").click();
  await expect(form.getByTestId("microphone-notice")).toHaveText("Saved.");
  expect(patches).toHaveLength(5);
  expect(patches[4]).toEqual({ profile_slug: "audiomoth-48k" });

  // Renaming alone does not stop recording and must not prompt.
  await form.getByTestId("microphone-name").fill("Pond North");
  await form.getByTestId("microphone-save").click();
  await expect(page.getByTestId("confirm")).toHaveCount(0);
  await expect(form.getByTestId("microphone-notice")).toHaveText("Saved.");
  expect(patches).toHaveLength(6);
  expect(patches[5]).toEqual({ name: "Pond North" });
});
