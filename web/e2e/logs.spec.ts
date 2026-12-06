// Station › Diagnostics › Logs: the recent lines (`GET /logs`), then the live
// ones (`GET /logs/stream`, server-sent events), the filters in both reads,
// a stream that breaks off, and a station that does not serve its logs.
// The playback answers the stream with a body that ends, so every stream
// here breaks off at once and the panel connects again after its wait; only
// the hidden tab's test keeps one open, until the page calls it off.
import { expect, type Page, type Route, test } from "@playwright/test";
import { asked, playBack, type Schemas } from "./api.ts";

function line(minute: number, message: string, more: Partial<Schemas["LogLine"]> = {}) {
  return {
    time: `2026-12-05T18:${String(minute).padStart(2, "0")}:00Z`,
    component_id: "birdnet",
    level: "info",
    message,
    fields: {},
    ...more,
  } satisfies Schemas["LogLine"];
}

/** What the station holds, newest first, as `GET /logs` lists it. */
const RECENT = {
  items: [
    line(41, "analysed 12 recordings", { level: "warning" }),
    line(40, "recorder started", { component_id: "recorder:usb-1", level: "info" }),
  ],
  next_cursor: null,
};

const LIVE = line(42, "a new line from the stream");

/** A body of server-sent events: a comment, then one message per line. */
function events(...lines: Schemas["LogLine"][]): string {
  return `: stream open\n\n${lines.map((item) => `data: ${JSON.stringify(item)}\n\n`).join("")}`;
}

/** Answers the stream: `answers` in turn, the last one for every later request. */
async function streamWith(
  page: Page,
  answers: ((route: Route) => Promise<void>)[],
): Promise<{ count: () => number }> {
  let count = 0;
  await page.route("**/api/v1/logs/stream*", (route) => {
    const answer = answers[Math.min(count, answers.length - 1)];
    count += 1;
    return answer ? answer(route) : route.abort();
  });
  return { count: () => count };
}

const live = (route: Route) =>
  route.fulfill({ status: 200, contentType: "text/event-stream", body: events(LIVE) });

test("the recent lines come first, oldest on top, then each line of the stream", async ({
  page,
}) => {
  await playBack(page, { "/logs": RECENT });
  await streamWith(page, [live]);
  await page.goto("/station/diagnostics");
  const rows = page.getByTestId("logs-lines").getByRole("listitem");
  await expect(rows).toHaveCount(3);
  await expect(rows.nth(0)).toContainText("recorder started");
  await expect(rows.nth(1)).toContainText("analysed 12 recordings");
  await expect(rows.nth(1)).toContainText("Warning");
  await expect(rows.nth(2)).toContainText("a new line from the stream");
  // The time in the station's zone, the service by the app's name for it.
  await expect(rows.nth(2)).toContainText("BirdNET");
  await expect(page.getByTestId("logs-coverage")).toBeVisible();
  await expect(page.getByTestId("logs-windows")).toBeVisible();
});

test("the service and the lowest level reach both reads", async ({ page }) => {
  await playBack(page, { "/logs": RECENT });
  await streamWith(page, [live]);
  await page.goto("/station/diagnostics");
  await expect(page.getByTestId("logs-lines").getByRole("listitem")).toHaveCount(3);

  let recent = asked(page, "/logs", { component_id: "birdnet" });
  let stream = asked(page, "/logs/stream", { component_id: "birdnet" });
  await page.getByTestId("logs-service").selectOption("birdnet");
  await recent;
  await stream;

  recent = asked(page, "/logs", { component_id: "birdnet", min_level: "warning" });
  stream = asked(page, "/logs/stream", { component_id: "birdnet", min_level: "warning" });
  await page.getByTestId("logs-level").selectOption("warning");
  await recent;
  await stream;
});

test("a stream the station cannot open is told, and asked for again after its wait", async ({
  page,
}) => {
  await playBack(page, { "/logs": RECENT });
  const stream = await streamWith(page, [
    (route) =>
      route.fulfill({
        status: 503,
        contentType: "application/problem+json",
        headers: { "Retry-After": "2" },
        body: JSON.stringify({
          title: "Service Unavailable",
          status: 503,
          code: "log_source_unavailable",
        }),
      }),
    live,
  ]);
  await page.goto("/station/diagnostics");
  const status = page.getByTestId("logs-status");
  await expect(status).toContainText("The station cannot read its log lines right now.");
  await expect(status).toContainText("Connecting again in 2 s");
  // The recent lines stay on screen meanwhile.
  await expect(page.getByTestId("logs-lines").getByRole("listitem")).toHaveCount(2);
  // After the station's wait the stream is asked for again and its line comes.
  await expect(page.getByTestId("logs-lines")).toContainText("a new line from the stream", {
    timeout: 6_000,
  });
  expect(stream.count()).toBeGreaterThanOrEqual(2);
});

test("a paused list stays as it is and counts what arrives meanwhile", async ({ page }) => {
  await playBack(page, { "/logs": RECENT });
  await streamWith(page, [live]);
  await page.goto("/station/diagnostics");
  const rows = page.getByTestId("logs-lines").getByRole("listitem");
  await expect(rows).toHaveCount(3);
  await page.getByTestId("logs-pause").click();
  await expect(page.getByTestId("logs-pause")).toHaveText("Follow");
  // The stream broke off and comes again with its line; the list stands still.
  await expect(page.getByTestId("logs-missed")).toContainText("New lines while paused", {
    timeout: 6_000,
  });
  await expect(rows).toHaveCount(3);
  await page.getByTestId("logs-pause").click();
  await expect(page.getByTestId("logs-missed")).toHaveCount(0);
  await expect(rows.last()).toContainText("a new line from the stream");
});

/** Sets whether the page's tab is visible, as the browser reports it, and tells the page. */
async function showTab(page: Page, visible: boolean): Promise<void> {
  await page.evaluate((visible) => {
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      get: () => (visible ? "visible" : "hidden"),
    });
    document.dispatchEvent(new Event("visibilitychange"));
  }, visible);
}

test("a hidden tab closes the stream, and a shown one connects again", async ({ page }) => {
  await playBack(page, { "/logs": RECENT });
  // The stream stays open, as the station keeps it, until the page calls it off.
  await page.route("**/api/v1/logs/stream*", () => undefined);
  const opened = asked(page, "/logs/stream", {});
  await page.goto("/station/diagnostics");
  await opened;
  const status = page.getByTestId("logs-status");
  await expect(page.getByTestId("logs-lines").getByRole("listitem")).toHaveCount(2);

  const closed = page.waitForEvent(
    "requestfailed",
    (request) => new URL(request.url()).pathname === "/api/v1/logs/stream",
  );
  await showTab(page, false);
  await closed;
  await expect(status).toContainText("Resting while the tab is hidden");

  const recent = asked(page, "/logs", {});
  const stream = asked(page, "/logs/stream", {});
  await showTab(page, true);
  await recent;
  await stream;
  await expect(status).not.toContainText("Resting while the tab is hidden");
});

test("a station that does not serve its logs says so once and is not asked again", async ({
  page,
}) => {
  await playBack(page);
  let reads = 0;
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === "/api/v1/logs") reads += 1;
  });
  await page.goto("/station/diagnostics");
  await expect(page.getByText("The station does not serve its logs")).toBeVisible();
  await expect(page.getByTestId("logs-pause")).toHaveCount(0);
  // Longer than the first two waits of the backoff together.
  await page.waitForTimeout(3_500);
  expect(reads).toBe(1);
});
