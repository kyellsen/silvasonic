// Station details and diagnostics (gw3, R1–R5):
// - R1: Detection inspector renders `Detection.details` for birds, bats, unknown keys, and none.
// - R2: Microphone inspector renders profile facts, handles unknown profiles, and lets operators
//       inspect available profiles beside the form.
// - R3: Station › Microphones narrows by `enrollment_state` beside `connection_state` in the URL
//       and hides the control when every microphone is enrolled.
// - R4: Station › Diagnostics › Logs supports text search (`q`), past windows (`from`/`to`) with
//       1h/24h presets and free times that stop the live tail, expandable structured `fields`, and
//       empty results naming the active filters.
// - R5: Station › Storage and Sync › Upload attempts narrows by 1h/24h presets and custom `from`/`to`.
import { expect, type Locator, type Page, test } from "@playwright/test";
import { asked, onPhone, playBack, recorded, type Schemas } from "./api.ts";
import {
  microphoneProfiles,
  microphonesWithPending,
  periodUploads,
  reported,
  stationDetailDetections,
  structuredLogs,
} from "./reported.ts";

function inspector(page: Page, phone: boolean): Locator {
  return page.getByTestId(phone ? "inspector-sheet" : "inspector");
}

async function closeSheetIfPhone(page: Page, phone: boolean): Promise<void> {
  if (phone) {
    await page.getByTestId("inspector-sheet").getByRole("button", { name: "Close" }).click();
  }
}

function factValue(container: Locator, term: string): Locator {
  return container
    .locator("dt", { hasText: new RegExp(`^${term}$`) })
    .locator("xpath=following-sibling::dd[1]");
}

const LOG_RANK: Record<Schemas["LogLevel"], number> = {
  debug: 0,
  info: 1,
  warning: 2,
  error: 3,
  critical: 4,
};

function filterLogs(lines: readonly Schemas["LogLine"][], params: URLSearchParams) {
  const components = params
    .getAll("component_id")
    .flatMap((value) => value.split(","))
    .filter(Boolean);
  const minLevel = params.get("min_level") as Schemas["LogLevel"] | null;
  const q = params.get("q")?.toLowerCase() ?? null;
  const from = params.get("from");
  const to = params.get("to");
  const fromMs = from ? Date.parse(from) : null;
  const toMs = to ? Date.parse(to) : null;
  return lines.filter((item) => {
    if (
      components.length > 0 &&
      !components.some(
        (wanted) => item.component_id === wanted || item.component_id.startsWith(`${wanted}:`),
      )
    ) {
      return false;
    }
    if (minLevel && LOG_RANK[item.level] < LOG_RANK[minLevel]) return false;
    if (q && !item.message.toLowerCase().includes(q)) return false;
    const t = Date.parse(item.time);
    if (fromMs !== null && t < fromMs) return false;
    if (toMs !== null && t >= toMs) return false;
    return true;
  });
}

function filterUploads(items: readonly Schemas["Upload"][], params: URLSearchParams) {
  const success = params.get("success");
  const from = params.get("from");
  const to = params.get("to");
  const fromMs = from ? Date.parse(from) : null;
  const toMs = to ? Date.parse(to) : null;
  return items.filter((item) => {
    if (success !== null && String(item.success) !== success) return false;
    const t = Date.parse(item.attempted_at);
    if (fromMs !== null && t < fromMs) return false;
    if (toMs !== null && t >= toMs) return false;
    return true;
  });
}

test("detection inspector shows bird settings, bat pass and clip window, unknown keys, and nothing extra when empty", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await playBack(page, {
    "/detections": { items: stationDetailDetections, next_cursor: null },
  });
  await page.goto("/discover");
  const rows = page.getByTestId("discover-detections").getByRole("button");
  await expect(rows).toHaveCount(3);

  // Bird detection: analyzer settings + location filter + unknown raw key.
  await rows.nth(0).click();
  const det = inspector(page, phone).getByTestId("detection-details");
  const birdSection = det.getByTestId("detection-analysis-details");
  await expect(birdSection).toBeVisible();
  await expect(factValue(birdSection, "Sensitivity")).toHaveText("1.25");
  await expect(factValue(birdSection, "Window overlap")).toHaveText("1.5 sec");
  await expect(factValue(birdSection, "Minimum confidence")).toHaveText("65%");
  await expect(factValue(birdSection, "Location filter")).toHaveText("On");
  await expect(factValue(birdSection, "Range model")).toHaveText("birdnet-meta-2.4");
  await expect(factValue(birdSection, "Latitude")).toHaveText("0.1234°");
  await expect(factValue(birdSection, "Longitude")).toHaveText("0.5678°");
  await expect(factValue(birdSection, "Calendar week")).toHaveText("20");
  await expect(factValue(birdSection, "custom_band_hz")).toHaveText("4.5\u00a0kHz");

  // Bat detection: pass settings and clip window.
  await closeSheetIfPhone(page, phone);
  await rows.nth(1).click();
  const batSection = det.getByTestId("detection-analysis-details");
  await expect(batSection).toBeVisible();
  await expect(factValue(batSection, "Minimum confidence")).toHaveText("50%");
  await expect(factValue(batSection, "Mean confidence")).toHaveText("78%");
  await expect(factValue(batSection, "Windows in pass")).toHaveText("5");
  await expect(factValue(batSection, "Clip window")).toHaveText("1.25 sec – 2.75 sec");

  // Detection without details: nothing extra is rendered.
  await closeSheetIfPhone(page, phone);
  await rows.nth(2).click();
  await expect(det).toContainText("European Robin");
  await expect(det.getByTestId("detection-analysis-details")).toHaveCount(0);
});

test("microphone inspector shows profile facts following the form's profile choice and marks unknown profiles", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const [first, second] = recorded.microphones.items as [
    Schemas["Microphone"],
    Schemas["Microphone"],
  ];
  const mics: Schemas["Microphone"][] = [
    { ...first, profile_slug: "ultramic_384_evo" },
    { ...second, profile_slug: "removed_profile" },
  ];

  await playBack(page, {
    "/info": { ...recorded.info, writes_enabled: true },
    "/microphones": { items: mics, next_cursor: null },
    "/microphone-profiles": { items: microphoneProfiles, next_cursor: null },
  });
  for (const mic of mics) {
    await page.route(`**/api/v1/microphones/${mic.id}`, (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: { ETag: `"mic-${mic.id}"` },
        body: JSON.stringify(mic),
      }),
    );
  }

  await page.goto("/station");
  const cards = page.getByTestId("microphone-card");
  await expect(cards).toHaveCount(2);

  // Known built-in profile in use; no second profile selector beside the form.
  await cards.nth(0).getByRole("button").first().click();
  const shown = inspector(page, phone).getByTestId("microphone-details");
  const captureSection = shown.getByTestId("microphone-capture-section");
  const knownFacts = captureSection.getByTestId("profile-facts");
  await expect(knownFacts).toHaveAttribute("data-profile-state", "known");
  await expect(knownFacts.getByTestId("profile-description")).toContainText(
    "Ultrasonic USB microphone",
  );
  await expect(factValue(knownFacts, "Origin")).toHaveText("Built-in");
  await expect(factValue(knownFacts, "Usage")).toHaveText("In use");
  await expect(factValue(knownFacts, "Sample rate")).toHaveText("384\u00a0kHz");
  await expect(factValue(knownFacts, "Sample format")).toHaveText("S16LE");
  await expect(factValue(knownFacts, "Gain")).toHaveText("6.0\u00a0dB");
  await expect(factValue(knownFacts, "Buffer size")).toHaveText("4,096 frames");
  await expect(factValue(knownFacts, "High-pass filter")).toHaveText("200\u00a0Hz");
  await expect(factValue(knownFacts, "Segment length")).toHaveText("15 sec");
  await expect(factValue(knownFacts, "File format")).toHaveText("FLAC");
  await expect(shown.getByTestId("profile-browser-toggle")).toHaveCount(0);
  await expect(shown.getByTestId("profile-browser-select")).toHaveCount(0);
  await expect(captureSection.getByTestId("profile-preview-note")).toHaveCount(0);

  // Picking another profile in MicrophoneForm updates the facts beside it directly.
  const formProfile = shown.getByTestId("microphone-profile");
  await formProfile.selectOption("meadow_custom");
  await expect(captureSection.getByTestId("profile-preview-note")).toBeVisible();
  await expect(factValue(knownFacts, "Origin")).toHaveText("Custom");
  await expect(factValue(knownFacts, "Usage")).toHaveText("Not in use");
  await expect(factValue(knownFacts, "Sample rate")).toHaveText("48\u00a0kHz");
  await expect(factValue(knownFacts, "Capture channels")).toHaveText("2");
  await expect(factValue(knownFacts, "High-pass filter")).toHaveText("Off");
  await expect(factValue(knownFacts, "File format")).toHaveText("WAV");

  // Discarding the form returns the facts to the saved profile.
  await shown.getByTestId("microphone-discard").click();
  await expect(captureSection.getByTestId("profile-preview-note")).toHaveCount(0);
  await expect(factValue(knownFacts, "Origin")).toHaveText("Built-in");
  await expect(factValue(knownFacts, "Sample rate")).toHaveText("384\u00a0kHz");

  // Unknown (deleted) profile displays its slug and says the profile is unknown,
  // and follows the form when an operator picks a known replacement or discards.
  await closeSheetIfPhone(page, phone);
  await cards.nth(1).getByRole("button").first().click();
  const unknownFacts = shown.getByTestId("microphone-capture-section").getByTestId("profile-facts");
  await expect(unknownFacts).toHaveAttribute("data-profile-state", "unknown");
  await expect(unknownFacts).toContainText("removed_profile");
  await expect(unknownFacts.getByTestId("profile-unknown")).toContainText("Unknown profile");

  await shown.getByTestId("microphone-profile").selectOption("meadow_custom");
  await expect(unknownFacts).toHaveAttribute("data-profile-state", "known");
  await expect(factValue(unknownFacts, "Sample rate")).toHaveText("48\u00a0kHz");
  await shown.getByTestId("microphone-discard").click();
  await expect(unknownFacts).toHaveAttribute("data-profile-state", "unknown");
  await expect(unknownFacts).toContainText("removed_profile");

  // On a read-only station, assigned profile facts still show while the form stays hidden.
  await page.unrouteAll();
  await playBack(page, {
    "/info": { ...recorded.info, writes_enabled: false },
    "/microphones": { items: mics, next_cursor: null },
    "/microphone-profiles": { items: microphoneProfiles, next_cursor: null },
  });
  await page.goto("/station");
  await page.getByTestId("microphone-card").nth(0).getByRole("button").first().click();
  await expect(
    inspector(page, phone)
      .getByTestId("microphone-details")
      .getByTestId("microphone-capture-section")
      .getByTestId("profile-facts"),
  ).toHaveAttribute("data-profile-state", "known");
  await expect(
    inspector(page, phone).getByTestId("microphone-details").getByTestId("microphone-form"),
  ).toHaveCount(0);
  await expect(
    inspector(page, phone).getByTestId("microphone-details").getByTestId("profile-browser-toggle"),
  ).toHaveCount(0);
});

test("microphones filter by enrollment_state in the URL and hide the control when all are enrolled", async ({
  page,
}) => {
  // All microphones enrolled: no enrollment filter control is shown.
  await playBack(page);
  await page.goto("/station");
  await expect(page.getByTestId("microphone-card")).toHaveCount(2);
  await expect(page.getByTestId("filter-connection")).toBeVisible();
  await expect(page.getByTestId("filter-enrollment")).toHaveCount(0);

  // With a microphone awaiting enrollment: filter appears beside connection and combines with it.
  await page.unrouteAll();
  await playBack(page, {
    "/microphones": { items: microphonesWithPending, next_cursor: null },
  });
  await page.goto("/station");
  await expect(page.getByTestId("microphone-card")).toHaveCount(3);
  const enrollment = page.getByTestId("filter-enrollment");
  const connection = page.getByTestId("filter-connection");
  await expect(enrollment).toBeVisible();
  await expect(connection).toBeVisible();

  const pendingReq = asked(page, "/microphones", { enrollment_state: "pending" });
  await enrollment.selectOption("pending");
  await pendingReq;
  await expect(page).toHaveURL(/[?&]enrollment=pending\b/);
  await expect(page.getByTestId("microphone-card")).toHaveCount(1);
  await expect(page.getByTestId("microphone-card").first()).toContainText("North Ridge USB");

  const combinedReq = asked(page, "/microphones", {
    connection_state: "connected",
    enrollment_state: "pending",
  });
  await connection.selectOption("connected");
  await combinedReq;
  await expect(page).toHaveURL(/[?&]connection=connected\b/);
  await expect(page).toHaveURL(/[?&]enrollment=pending\b/);

  // Reload reproduces the combined URL filters.
  const reloadReq = asked(page, "/microphones", {
    connection_state: "connected",
    enrollment_state: "pending",
  });
  await page.reload();
  await reloadReq;
  await expect(enrollment).toHaveValue("pending");
  await expect(connection).toHaveValue("connected");
  await expect(page.getByTestId("microphone-card")).toHaveCount(1);

  // Clearing both restores all three cards and clears URL parameters.
  await enrollment.selectOption("all");
  await expect(page).not.toHaveURL(/[?&]enrollment=/);
  await connection.selectOption("all");
  await expect(page).not.toHaveURL(/[?&](enrollment|connection)=/);
  await expect(page.getByTestId("microphone-card")).toHaveCount(3);
});

test("logs search, look back without live tail, open structured fields, and name empty filters", async ({
  page,
}) => {
  let streamCalls = 0;
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === "/api/v1/logs/stream") {
      streamCalls += 1;
    }
  });
  await playBack(page);
  await page.route("**/api/v1/logs?*", (route) => {
    const params = new URL(route.request().url()).searchParams;
    const items = filterLogs(structuredLogs, params);
    return route.fulfill({ json: { items, next_cursor: null } });
  });
  await page.route("**/api/v1/logs/stream*", () => {
    // Keep the live SSE connection pending until the page aborts it when entering look-back mode.
  });

  const firstStream = asked(page, "/logs/stream", {});
  await page.goto("/station/diagnostics");
  await firstStream;
  const rows = page.getByTestId("logs-lines").getByRole("listitem");
  await expect(rows).toHaveCount(3);
  expect(streamCalls).toBe(1);

  // Opening a log line displays its structured `fields` and toggles cleanly.
  const toggle = rows.last().getByTestId("logs-line-toggle");
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  const fieldsPanel = rows.last().getByTestId("logs-line-fields");
  await expect(fieldsPanel).toContainText("container_name");
  await expect(fieldsPanel).toContainText("silvasonic-birdnet");
  await expect(fieldsPanel).toContainText("20261205_184500.flac");
  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-expanded", "false");

  // Switching to "Last hour" stops the live tail, says so, and passes `from` and `to`.
  const hourReq = asked(page, "/logs", {
    from: "2026-12-05T17:50:00.000Z",
    to: "2026-12-05T18:50:00.000Z",
  });
  await page.getByTestId("logs-window-1h").click();
  await hourReq;
  await expect(page).toHaveURL(/[?&]log_window=1h\b/);
  await expect(page.getByTestId("logs-status")).toContainText("Live tail stopped");
  await expect(page.getByTestId("logs-status")).toContainText(
    /Last hour \(.*Dec 5.*0?6:50.*0?7:50\s*PM\)/,
  );
  await expect(page.getByTestId("logs-back-to-live")).toBeVisible();
  await expect(page.getByTestId("logs-pause")).toHaveCount(0);
  await expect(rows).toHaveCount(2);

  // Combine service, level, text search `q`, and window.
  await page.getByTestId("logs-service").selectOption("birdnet");
  await expect(page).toHaveURL(/[?&]log_service=birdnet\b/);
  await page.getByTestId("logs-level").selectOption("warning");
  await expect(page).toHaveURL(/[?&]log_level=warning\b/);
  const searchReq = asked(page, "/logs", {
    component_id: "birdnet",
    min_level: "warning",
    q: "timeout",
    from: "2026-12-05T17:50:00.000Z",
    to: "2026-12-05T18:50:00.000Z",
  });
  await page.getByTestId("logs-search").fill("timeout");
  await page.getByTestId("logs-search").press("Enter");
  await searchReq;
  await expect(rows).toHaveCount(1);
  await expect(rows.first()).toContainText("Analysis timeout on segment");

  // Empty result names every active filter that produced it.
  const emptyReq = asked(page, "/logs", { q: "no-such-phrase" });
  await page.getByTestId("logs-search").fill("no-such-phrase");
  await page.getByTestId("logs-search").press("Enter");
  await emptyReq;
  const empty = page.getByTestId("logs-empty");
  await expect(empty).toBeVisible();
  await expect(empty).toContainText("Service: BirdNET");
  await expect(empty).toContainText("Lowest level: Warning");
  await expect(empty).toContainText('Search: "no-such-phrase"');
  await expect(empty).toContainText(/Window: Last hour \(.*Dec 5.*0?6:50.*0?7:50\s*PM\)/);

  // Custom free times reject invalid inverted bounds, then send UTC bounds for Europe/Berlin.
  await page.getByTestId("logs-search-clear").click();
  await expect(page).not.toHaveURL(/[?&]log_q=/);
  await page.getByTestId("logs-service").selectOption("");
  await expect(page).not.toHaveURL(/[?&]log_service=/);
  await page.getByTestId("logs-level").selectOption("");
  await expect(page).not.toHaveURL(/[?&]log_level=/);
  await page.getByTestId("logs-window-custom").click();
  await page.getByTestId("logs-from").fill("2026-12-05T19:00");
  await page.getByTestId("logs-to").fill("2026-12-05T17:00");
  await page.getByTestId("logs-window-apply").click();
  await expect(page.getByTestId("logs-window-invalid")).toBeVisible();

  const customReq = asked(page, "/logs", {
    from: "2026-12-05T15:00:00.000Z",
    to: "2026-12-05T18:00:00.000Z",
  });
  await page.getByTestId("logs-from").fill("2026-12-05T16:00");
  await page.getByTestId("logs-to").fill("2026-12-05T19:00");
  await page.getByTestId("logs-window-apply").click();
  await customReq;
  await expect(rows).toHaveCount(1);
  await expect(rows.first()).toContainText("Recorder segment rotated");

  // Editing custom bounds survives changing another filter until Apply is pressed.
  await page.getByTestId("logs-from").fill("2026-12-05T15:30");
  await page.getByTestId("logs-service").selectOption("recorder");
  await expect(page).toHaveURL(/[?&]log_service=recorder\b/);
  await expect(page.getByTestId("logs-from")).toHaveValue("2026-12-05T15:30");
  const editedCustomReq = asked(page, "/logs", {
    component_id: "recorder",
    from: "2026-12-05T14:30:00.000Z",
    to: "2026-12-05T18:00:00.000Z",
  });
  await page.getByTestId("logs-window-apply").click();
  await editedCustomReq;
  await expect(rows).toHaveCount(1);
  await expect(rows.first()).toContainText("Recorder segment rotated");
  await page.getByTestId("logs-service").selectOption("");
  await expect(page).not.toHaveURL(/[?&]log_service=/);

  // No live stream was opened during any window query or after reload on a window URL.
  expect(streamCalls).toBe(1);
  await page.reload();
  await expect(rows).toHaveCount(1);
  await page.waitForTimeout(300);
  expect(streamCalls).toBe(1);

  // Returning to live restarts the live tail and clears the window from the URL.
  const backToLive = asked(page, "/logs/stream", {});
  await page.getByTestId("logs-back-to-live").click();
  await backToLive;
  await expect(page).not.toHaveURL(/[?&]log_(window|from|to)=/);
  expect(streamCalls).toBe(2);
  await expect(rows).toHaveCount(3);
  await expect(page.getByTestId("logs-pause")).toBeVisible();
  await expect(page.getByTestId("logs-back-to-live")).toHaveCount(0);
});

test("past log windows announce older pages behind next_cursor and prepend them on demand", async ({
  page,
}) => {
  let streamCalls = 0;
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === "/api/v1/logs/stream") {
      streamCalls += 1;
    }
  });
  await playBack(page);
  await page.route("**/api/v1/logs?*", (route) => {
    const params = new URL(route.request().url()).searchParams;
    const cursor = params.get("cursor");
    if (cursor === "older-page-2") {
      return route.fulfill({
        json: { items: [structuredLogs[2]], next_cursor: null },
      });
    }
    return route.fulfill({
      json: { items: structuredLogs.slice(0, 2), next_cursor: "older-page-2" },
    });
  });
  await page.route("**/api/v1/logs/stream*", () => undefined);

  await page.goto("/station/diagnostics?log_window=24h");
  const rows = page.getByTestId("logs-lines").getByRole("listitem");
  await expect(rows).toHaveCount(2);
  await expect(page.getByTestId("logs-more-banner")).toContainText("Older matching lines exist");

  const olderReq = asked(page, "/logs", { cursor: "older-page-2" });
  await page.getByTestId("logs-load-more").click();
  await olderReq;
  await expect(rows).toHaveCount(3);
  await expect(rows.first()).toContainText("Recorder segment rotated");
  await expect(page.getByTestId("logs-more-banner")).toHaveCount(0);
  expect(streamCalls).toBe(0);
});

test("logs do not claim empty filters before the first GET /logs answer arrives", async ({
  page,
}) => {
  let releaseLogs!: () => void;
  const gate = new Promise<void>((resolve) => {
    releaseLogs = resolve;
  });
  await playBack(page);
  await page.route("**/api/v1/logs?*", async (route) => {
    await gate;
    await route.fulfill({ json: { items: [], next_cursor: null } });
  });
  await page.route("**/api/v1/logs/stream*", () => undefined);

  const pendingReq = asked(page, "/logs", { q: "timeout" });
  await page.goto("/station/diagnostics?log_q=timeout");
  await pendingReq;
  await expect(page.getByTestId("logs-status")).toContainText("Connecting");
  await expect(page.getByTestId("logs-empty")).toHaveCount(0);

  releaseLogs();
  await expect(page.getByTestId("logs-empty")).toContainText('Search: "timeout"');
});

test("upload attempts narrow by 1h, 24h and custom periods combined with outcome in the URL", async ({
  page,
}) => {
  await playBack(page, reported);
  await page.route("**/api/v1/sync/uploads?*", (route) => {
    const params = new URL(route.request().url()).searchParams;
    const items = filterUploads(periodUploads, params);
    return route.fulfill({ json: { items, next_cursor: null } });
  });

  await page.goto("/station/storage");
  const rows = page.getByTestId("uploads").getByRole("button");
  await expect(rows).toHaveCount(4);

  // Last hour preset sends exact from/to and keeps it in the URL.
  const hourReq = asked(page, "/sync/uploads", {
    from: "2026-12-05T17:50:00.000Z",
    to: "2026-12-05T18:50:00.000Z",
  });
  await page.getByTestId("uploads-period-1h").click();
  await hourReq;
  await expect(page).toHaveURL(/[?&]uploads_period=1h\b/);
  await expect(page.getByTestId("uploads-period-window")).toContainText(
    /Last hour \(.*Dec 5.*0?6:50.*0?7:50\s*PM\)/,
  );
  await expect(rows).toHaveCount(2);

  // Combines with failed outcome filter.
  const failedHourReq = asked(page, "/sync/uploads", {
    success: "false",
    from: "2026-12-05T17:50:00.000Z",
    to: "2026-12-05T18:50:00.000Z",
  });
  await page.getByTestId("filter-uploads").selectOption("failed");
  await failedHourReq;
  await expect(rows).toHaveCount(1);
  await expect(rows.first()).toContainText("connection timed out");

  // Last 24 hours preset expands to both failures within 24h and survives reload.
  const dayReq = asked(page, "/sync/uploads", {
    success: "false",
    from: "2026-12-04T18:50:00.000Z",
    to: "2026-12-05T18:50:00.000Z",
  });
  await page.getByTestId("uploads-period-24h").click();
  await dayReq;
  await expect(page).toHaveURL(/[?&]uploads_period=24h\b/);
  await expect(page.getByTestId("uploads-period-window")).toContainText(
    /Last 24 hours \(.*Dec 4.*0?7:50\s*PM.*Dec 5.*0?7:50\s*PM\)/,
  );
  await expect(rows).toHaveCount(2);

  await page.reload();
  await expect(page.getByTestId("filter-uploads")).toHaveValue("failed");
  await expect(page.getByTestId("uploads-period-24h")).toHaveAttribute("aria-checked", "true");
  await expect(rows).toHaveCount(2);

  // Custom period rejects inverted bounds and applies valid UTC bounds for Europe/Berlin.
  await page.getByTestId("filter-uploads").selectOption("all");
  await expect(page).not.toHaveURL(/[?&]uploads=/);
  await page.getByTestId("uploads-period-custom").click();
  await page.getByTestId("uploads-from").fill("2026-12-05T18:00");
  await page.getByTestId("uploads-to").fill("2026-12-05T12:00");
  await page.getByTestId("uploads-period-apply").click();
  await expect(page.getByTestId("uploads-period-invalid")).toBeVisible();

  const customReq = asked(page, "/sync/uploads", {
    from: "2026-12-03T08:00:00.000Z",
    to: "2026-12-03T11:00:00.000Z",
  });
  await page.getByTestId("uploads-from").fill("2026-12-03T09:00");
  await page.getByTestId("uploads-to").fill("2026-12-03T12:00");
  await page.getByTestId("uploads-period-apply").click();
  await customReq;
  await expect(page).toHaveURL(/[?&]uploads_from=2026-12-03T09(?:%3A|:)00\b/);
  await expect(rows).toHaveCount(1);

  // Editing custom upload bounds survives changing the outcome filter until Apply.
  await page.getByTestId("uploads-from").fill("2026-12-03T08:00");
  await page.getByTestId("filter-uploads").selectOption("succeeded");
  await expect(page).toHaveURL(/[?&]uploads=succeeded\b/);
  await expect(page.getByTestId("uploads-from")).toHaveValue("2026-12-03T08:00");
  const editedUploadReq = asked(page, "/sync/uploads", {
    success: "true",
    from: "2026-12-03T07:00:00.000Z",
    to: "2026-12-03T11:00:00.000Z",
  });
  await page.getByTestId("uploads-period-apply").click();
  await editedUploadReq;
  await expect(page).toHaveURL(/[?&]uploads_from=2026-12-03T08(?:%3A|:)00\b/);
  await expect(rows).toHaveCount(1);
  await page.getByTestId("filter-uploads").selectOption("all");
  await expect(page).not.toHaveURL(/[?&]uploads=/);

  // Returning to all time clears period URL params and shows all four attempts.
  await page.getByTestId("uploads-period-all").click();
  await expect(page).not.toHaveURL(/[?&]uploads_(period|from|to)=/);
  await expect(page.getByTestId("uploads-period-window")).toHaveCount(0);
  await expect(rows).toHaveCount(4);
});

test("custom windows inside a clock change are refused at the control and from a URL without sending requests", async ({
  page,
}) => {
  let logCalls = 0;
  let streamCalls = 0;
  let uploadCalls = 0;
  page.on("request", (request) => {
    const pathname = new URL(request.url()).pathname;
    if (pathname === "/api/v1/logs") logCalls += 1;
    if (pathname === "/api/v1/logs/stream") streamCalls += 1;
    if (pathname === "/api/v1/sync/uploads") uploadCalls += 1;
  });

  await playBack(page, reported);
  await page.route("**/api/v1/logs?*", (route) =>
    route.fulfill({ json: { items: structuredLogs, next_cursor: null } }),
  );
  await page.route("**/api/v1/logs/stream*", () => undefined);
  await page.route("**/api/v1/sync/uploads?*", (route) =>
    route.fulfill({ json: { items: periodUploads, next_cursor: null } }),
  );

  // 1. LogsCard control refusal: typing bounds across Europe/Berlin spring-forward sends no request.
  const firstStream = asked(page, "/logs/stream", {});
  await page.goto("/station/diagnostics");
  await firstStream;
  const logsBeforeApply = logCalls;
  const streamsBeforeApply = streamCalls;

  await page.getByTestId("logs-window-custom").click();
  await page.getByTestId("logs-from").fill("2026-03-29T02:30");
  await page.getByTestId("logs-to").fill("2026-03-29T03:00");
  await page.getByTestId("logs-window-apply").click();

  const logInvalid = page.getByTestId("logs-window-invalid");
  await expect(logInvalid).toBeVisible();
  await expect(logInvalid).toHaveAttribute("role", "alert");
  await expect(logInvalid).toContainText("Europe/Berlin");
  await page.waitForTimeout(250);
  expect(logCalls).toBe(logsBeforeApply);
  expect(streamCalls).toBe(streamsBeforeApply);

  // 2. LogsCard direct URL refusal: shows the same refusal instead of starting live tail.
  logCalls = 0;
  streamCalls = 0;
  await page.goto("/station/diagnostics?log_from=2026-03-29T02:30&log_to=2026-03-29T03:00");
  await expect(page.getByTestId("logs-window-invalid")).toBeVisible();
  await expect(page.getByTestId("logs-window-invalid")).toContainText("Europe/Berlin");
  await expect(page.getByTestId("logs-from")).toHaveValue("2026-03-29T02:30");
  await expect(page.getByTestId("logs-to")).toHaveValue("2026-03-29T03:00");
  await page.waitForTimeout(300);
  expect(logCalls).toBe(0);
  expect(streamCalls).toBe(0);

  // 3. UploadsCard control refusal: typing DST-gap bounds sends no request.
  await page.goto("/station/storage");
  await expect(page.getByTestId("uploads").getByRole("button")).toHaveCount(4);
  const uploadsBeforeApply = uploadCalls;

  await page.getByTestId("uploads-period-custom").click();
  await page.getByTestId("uploads-from").fill("2026-03-29T02:30");
  await page.getByTestId("uploads-to").fill("2026-03-29T03:00");
  await page.getByTestId("uploads-period-apply").click();

  const uploadInvalid = page.getByTestId("uploads-period-invalid");
  await expect(uploadInvalid).toBeVisible();
  await expect(uploadInvalid).toHaveAttribute("role", "alert");
  await expect(uploadInvalid).toContainText("Europe/Berlin");
  await page.waitForTimeout(250);
  expect(uploadCalls).toBe(uploadsBeforeApply);

  // 4. UploadsCard direct URL refusal: shows the same refusal instead of loading all uploads.
  uploadCalls = 0;
  await page.goto("/station/storage?uploads_from=2026-03-29T02:30&uploads_to=2026-03-29T03:00");
  await expect(page.getByTestId("uploads-period-invalid")).toBeVisible();
  await expect(page.getByTestId("uploads-period-invalid")).toContainText("Europe/Berlin");
  await expect(page.getByTestId("uploads-from")).toHaveValue("2026-03-29T02:30");
  await expect(page.getByTestId("uploads-to")).toHaveValue("2026-03-29T03:00");
  await page.waitForTimeout(300);
  expect(uploadCalls).toBe(0);
});

test("logs search field keeps its exact accessible name with and without text", async ({
  page,
}) => {
  await playBack(page, reported);
  await page.route("**/api/v1/logs?*", (route) =>
    route.fulfill({ json: { items: structuredLogs, next_cursor: null } }),
  );
  await page.route("**/api/v1/logs/stream*", () => undefined);

  await page.goto("/station/diagnostics");

  // Empty state: searchbox is found by role and exact name.
  const searchbox = page.getByRole("searchbox", { name: "Search messages", exact: true });
  await expect(searchbox).toBeVisible();
  await expect(searchbox).toHaveValue("");

  // With text typed and clear button shown: searchbox keeps the exact same accessible name.
  await searchbox.fill("timeout");
  const clearButton = page.getByRole("button", { name: "Clear search", exact: true });
  await expect(clearButton).toBeVisible();
  await expect(searchbox).toBeVisible();
  await expect(searchbox).toHaveValue("timeout");

  // Clearing returns to empty with the same accessible name.
  await clearButton.click();
  await expect(clearButton).toHaveCount(0);
  await expect(searchbox).toBeVisible();
  await expect(searchbox).toHaveValue("");
});
