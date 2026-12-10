// The Console in front of a fleet server (ADR-0047 §2.7, console draft §4):
// the everyday view of the stations, the one most in need first, with the
// alerts open across all of them; and the addresses of the other app, which
// lead to the home of the one the server serves.
import { expect, type Route, test } from "@playwright/test";
import { clock, playBack, recorded } from "./api.ts";
import { fleet, healthy, silent as silentStation } from "./fleet.ts";

/** The station's reads that a fleet server does not serve. */
const STATION_READS = ["/api/v1/station", "/api/v1/microphones", "/api/v1/station/status"];

test("the stations open with the silent one first and the alerts of all of them", async ({
  page,
}) => {
  await playBack(page, fleet);
  const asked: string[] = [];
  page.on("request", (request) => asked.push(new URL(request.url()).pathname));
  await page.goto("/");
  await expect(page).toHaveURL(/\/stations$/);
  await expect(page).toHaveTitle("Stations · Silvasonic Console");

  const cards = page.getByTestId("fleet-station");
  await expect(cards).toHaveCount(2);

  const silent = cards.first();
  await expect(silent).toHaveAttribute("data-state", "silent");
  await expect(silent.getByRole("heading")).toHaveText("Teich Süd");
  await expect(silent).toContainText("No contact · Last contact: 3 hr. ago");
  // Told in the station's zone, named: 15:50 UTC is 16:50 in Berlin.
  await expect(silent.getByTestId("fleet-station-silent")).toHaveText(
    /^No contact since Dec 5, 04:50\sPM \(Europe\/Berlin\)$/,
  );
  await expect(silent.getByTestId("fleet-station-alerts")).toHaveText("Critical: 1");
  // What it last reported, as such, and with a hollow dot: nobody vouches for the present.
  await expect(silent.getByTestId("fleet-station-recording")).toHaveText(
    "Last reported: 1 of 1 microphones",
  );
  const silentMicrophone = silent.getByTestId("fleet-station-microphones").getByRole("listitem");
  await expect(silentMicrophone).toHaveText(
    /AudioMoth USB\s*Last reported: Recording · 3 hr\. ago/,
  );
  await expect(silentMicrophone.locator("[data-tone]")).toHaveAttribute("data-tone", "unknown");

  const ok = cards.last();
  await expect(ok).toHaveAttribute("data-state", "ok");
  await expect(ok.getByRole("heading")).toHaveText(healthy.name);
  await expect(ok).toContainText("In order · Last contact: 40 sec. ago");
  await expect(ok.getByTestId("fleet-station-recording")).toHaveText("2 of 2 microphones");
  const microphones = ok.getByTestId("fleet-station-microphones").getByRole("listitem");
  await expect(microphones).toHaveCount(recorded.microphones.items.length);
  for (const microphone of recorded.microphones.items) {
    const row = microphones.filter({ hasText: microphone.name });
    await expect(row).toContainText("Recording · 1 min. ago");
    await expect(row.locator("[data-tone]")).toHaveAttribute("data-tone", "success");
  }
  await expect(ok.getByTestId("fleet-station-alerts")).toHaveCount(0);
  await expect(ok).not.toContainText("Last reported");
  await expect(ok).toContainText("Clock");
  await expect(ok).toContainText("Synchronised");
  await expect(ok).toContainText("Detections today");
  await expect(ok).toContainText("47 (6 species)");

  const alerts = page.getByTestId("alerts").getByRole("listitem");
  await expect(alerts).toHaveCount(1);
  await expect(alerts).toContainText("A station has stopped reporting");
  await expect(alerts).toContainText("Teich Süd · last report 3 hr. ago");

  expect(asked.filter((path) => STATION_READS.includes(path))).toEqual([]);
});

test("an address of the Station app leads a fleet server's visitor to the stations", async ({
  page,
}) => {
  await playBack(page, fleet);
  await page.goto("/station/storage");
  await expect(page).toHaveURL(/\/stations$/);
  await expect(page.getByTestId("fleet-station")).toHaveCount(2);
});

test("the Console's address leads a station's visitor to the Station app", async ({ page }) => {
  await playBack(page);
  const asked: string[] = [];
  page.on("request", (request) => asked.push(new URL(request.url()).pathname));
  await page.goto("/stations");
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByTestId("fleet-station")).toHaveCount(0);
  await expect(page.getByRole("navigation").first()).toBeVisible();
  expect(asked.filter((path) => path === "/api/v1/stations")).toEqual([]);
});

test("a fleet without a station says that none has reported yet", async ({ page }) => {
  await playBack(page, { ...fleet, "/stations": { items: [], next_cursor: null } });
  await page.goto("/stations");
  await expect(page.getByText("No station has reported yet")).toBeVisible();
});

test("a fleet server that does not answer is never taken for a station", async ({ page }) => {
  await playBack(page, fleet);
  await page.route(
    (url) => url.pathname === "/api/v1/stations",
    (route) => route.abort(),
  );
  await page.route(
    (url) => url.pathname === "/api/v1/alerts",
    (route) =>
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
  await page.goto("/stations");
  await expect(page.getByText("The fleet server does not answer.")).toBeVisible();
  await expect(page.getByText("The fleet server ran into an internal error.")).toBeVisible();
  await expect(page.getByText(/The station/)).toHaveCount(0);
});

test("a station without a known zone, or without a list of microphones, says so", async ({
  page,
}) => {
  const vague = {
    ...silentStation,
    report: {
      ...silentStation.report,
      station: { ...silentStation.report.station, timezone: "Not/AZone" },
      microphones: null,
    },
  };
  await playBack(page, { ...fleet, "/stations": { items: [vague], next_cursor: null } });
  await page.goto("/stations");
  const card = page.getByTestId("fleet-station");
  await expect(card.getByTestId("fleet-station-silent")).toHaveText(
    /^No contact since Dec 5, 03:50\sPM UTC; the station names no time zone this browser knows$/,
  );
  await expect(card).toContainText("Its last report has no list of microphones.");
});

test("a fleet larger than one page says that the list is cut", async ({ page }) => {
  await playBack(page, {
    ...fleet,
    "/stations": { items: [healthy, silentStation], next_cursor: "next" },
    "/alerts": { ...fleet["/alerts"], next_cursor: "next" },
  });
  await page.goto("/stations");
  await expect(page.getByTestId("fleet-stations-cut")).toHaveText(
    "The server has more stations than the 2 shown here.",
  );
  await expect(page.getByTestId("fleet-alerts-cut")).toHaveText(
    "The server has more alerts than the 1 shown here.",
  );
});

test("the stations are read again at once when the tab is shown again", async ({ page }) => {
  await playBack(page, fleet);
  let reads = 0;
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === "/api/v1/stations") reads += 1;
  });
  await page.goto("/stations");
  await expect(page.getByTestId("fleet-station")).toHaveCount(2);
  expect(reads).toBe(1);
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect.poll(() => reads).toBe(2);
});

test("a list the server does not give again stays, as of when it came, and claims no present", async ({
  page,
}) => {
  await playBack(page, fleet, { ticking: true });
  await page.goto("/stations");
  const ok = page.getByTestId("fleet-station").last();
  await expect(ok.getByTestId("fleet-station-recording")).toHaveText("2 of 2 microphones");
  await expect(page.locator('[data-tone="success"]')).toHaveCount(
    recorded.microphones.items.length + 1,
  );

  const list = (url: URL) => url.pathname === "/api/v1/stations";
  const away = (route: Route) => route.abort();
  await page.route(list, away);
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  const stale = page.getByTestId("query-stale");
  await expect(stale).toHaveText(
    /^\s*As of 07:50\sPM · The fleet server does not answer\. The page tries again by itself\.$/,
  );
  // The list stays, every station in it as the server last judged it.
  await expect(page.getByTestId("fleet-station")).toHaveCount(2);
  await expect(ok).toContainText("Last reported: In order · Last contact:");
  await expect(ok.getByTestId("fleet-station-recording")).toHaveText(
    "Last reported: 2 of 2 microphones",
  );
  for (const row of await ok.getByTestId("fleet-station-microphones").getByRole("listitem").all()) {
    await expect(row).toContainText("Last reported: Recording");
  }
  await expect(page.locator('[data-tone="success"]')).toHaveCount(0);

  // A day later the line names the date; it stays as long as the list is old.
  await page.clock.setSystemTime(new Date(Date.parse(clock.now) + 24 * 3600_000));
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(stale).toHaveText(/^\s*As of Dec 5, 07:50\sPM · The fleet server does not answer\./);

  // The server answers again: the list is the present once more.
  await page.unroute(list, away);
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(stale).toHaveCount(0);
  await expect(ok.getByTestId("fleet-station-recording")).toHaveText("2 of 2 microphones");
});

test.describe("in German", () => {
  test.use({ locale: "de-DE" });

  test("the stations speak German", async ({ page }) => {
    await playBack(page, fleet);
    await page.goto("/stations");
    await expect(page).toHaveTitle("Stationen · Silvasonic Konsole");
    const silent = page.getByTestId("fleet-station").first();
    await expect(silent).toContainText("Ohne Kontakt · Letzter Kontakt: vor 3 Std.");
    await expect(silent.getByTestId("fleet-station-silent")).toHaveText(
      /^Kein Kontakt seit 5\. Dez\., 16:50 \(Europe\/Berlin\)$/,
    );
    await expect(silent).toContainText("Zuletzt gemeldet: Nimmt auf");
    await expect(page.getByTestId("alerts")).toContainText("Eine Station meldet sich nicht mehr");

    await page
      .getByTestId("fleet-station")
      .last()
      .getByRole("link", { name: healthy.name })
      .click();
    await expect(page).toHaveURL(new RegExp(`/stations/${healthy.id}$`));
    await expect(page.getByTestId("fleet-back")).toContainText("Alle Stationen");
    await expect(page.getByTestId("fleet-detail-status")).toContainText("Synchronisiert");
    await expect(page.getByTestId("fleet-timeline-days")).toContainText("47 Erkennungen");
  });
});

test("the station detail page shows status, microphones, storage, timeline, alerts and manages tokens", async ({
  page,
}) => {
  await playBack(page, fleet);
  let tokens = [...fleet["/station-tokens"].items];
  const csrfHeaders: string[] = [];
  await page.route(
    (url) => url.pathname === "/api/v1/station-tokens",
    async (route) => {
      if (route.request().method() === "GET") {
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ items: tokens, next_cursor: null }),
        });
        return;
      }
      if (route.request().method() === "POST") {
        csrfHeaders.push(route.request().headers()["x-silvasonic-csrf"] ?? "");
        const body = route.request().postDataJSON() as { name: string; station_id: string };
        const created = {
          id: "01a24794-5071-7293-aedf-4a5b6c7d8e9f",
          name: body.name,
          token_prefix: "sft_abcd",
          station_id: body.station_id,
          created_at: clock.now,
          last_used_at: null,
          token: "sft_abcd_secret_shown_once_123456",
        };
        tokens = [...tokens, created];
        await route.fulfill({
          status: 201,
          contentType: "application/json",
          body: JSON.stringify(created),
        });
        return;
      }
      await route.fallback();
    },
  );
  await page.route(
    (url) => url.pathname.startsWith("/api/v1/station-tokens/"),
    async (route) => {
      if (route.request().method() === "DELETE") {
        csrfHeaders.push(route.request().headers()["x-silvasonic-csrf"] ?? "");
        const id = route.request().url().split("/").pop();
        tokens = tokens.filter((t) => t.id !== id);
        await route.fulfill({ status: 204 });
        return;
      }
      await route.fallback();
    },
  );

  await page.goto("/stations");
  await page.getByTestId("fleet-station").last().getByRole("link", { name: healthy.name }).click();
  await expect(page).toHaveURL(new RegExp(`/stations/${healthy.id}$`));
  await expect(page.getByTestId("fleet-station-detail")).toHaveAttribute("data-state", "ok");
  await expect(page.getByTestId("fleet-detail-status")).toContainText("Synchronised");
  await expect(page.getByTestId("fleet-detail-microphones")).toContainText(
    recorded.microphones.items[0]?.name ?? "",
  );
  await expect(page.getByTestId("fleet-detail-storage")).toContainText("Usage");
  await expect(page.getByTestId("fleet-detail-storage")).toContainText("Retention level");
  await expect(page.getByTestId("fleet-timeline-days")).toContainText("47 detections");
  await expect(page.getByTestId("fleet-detail-alerts")).toBeVisible();

  await expect(page.getByTestId("fleet-token-row")).toHaveCount(1);
  await page.getByTestId("fleet-token-name-input").fill("Rotation token");
  await page.getByTestId("fleet-token-create").click();
  await expect(page.getByTestId("fleet-token-secret")).toHaveText(
    "sft_abcd_secret_shown_once_123456",
  );
  await expect(page.getByTestId("fleet-token-copy")).toBeVisible();
  await page.getByTestId("fleet-token-dismiss").click();
  await expect(page.getByTestId("fleet-token-created")).toHaveCount(0);
  await expect(page.getByTestId("fleet-token-row")).toHaveCount(2);

  // Revoking a fleet station token asks first and explains that the station stops reporting.
  await page.getByTestId("fleet-token-revoke").first().click();
  const confirmDialog = page.getByTestId("confirm");
  await expect(confirmDialog).toBeVisible();
  await expect(confirmDialog).toContainText("stops reporting");
  await confirmDialog.getByRole("button", { name: "Cancel" }).click();
  await expect(confirmDialog).toHaveCount(0);
  await expect(page.getByTestId("fleet-token-row")).toHaveCount(2);
  expect(csrfHeaders).toEqual(["1"]);

  await page.getByTestId("fleet-token-revoke").first().click();
  await expect(confirmDialog).toBeVisible();
  await expect(confirmDialog.getByTestId("confirm-action")).toBeEnabled();
  await confirmDialog.getByTestId("confirm-action").click();
  await expect(page.getByTestId("fleet-token-row")).toHaveCount(1);
  expect(csrfHeaders).toEqual(["1", "1"]);

  await page.getByTestId("fleet-back").click();
  await expect(page).toHaveURL(/\/stations$/);
});

test("the silent station detail page shows its silence banner, open alerts and empty states", async ({
  page,
}) => {
  await playBack(page, fleet);
  await page.goto(`/stations/${silentStation.id}`);
  await expect(page.getByTestId("fleet-station-detail")).toHaveAttribute("data-state", "silent");
  await expect(page.getByTestId("fleet-detail-silent")).toHaveText(
    /^No contact since Dec 5, 04:50\sPM \(Europe\/Berlin\)$/,
  );
  await expect(page.getByTestId("fleet-detail-alert-badges")).toHaveText("Critical: 1");
  await expect(page.getByTestId("fleet-detail-alerts")).toContainText(
    "A station has stopped reporting",
  );
  await expect(page.getByTestId("fleet-detail-timeline")).toContainText(
    "No daily detection counts have been reported yet.",
  );
  await expect(page.getByTestId("fleet-tokens-none")).toBeVisible();
});

test("an unknown station id shows a not-found state", async ({ page }) => {
  await playBack(page, fleet);
  const missingId = "00000000-0000-0000-0000-000000000000";
  await page.route(
    (url) => url.pathname === `/api/v1/stations/${missingId}`,
    (route) =>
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
  await page.goto(`/stations/${missingId}`);
  await expect(page.getByText("Station not found")).toBeVisible();
  await expect(
    page.getByText("No station with this id has reported to the fleet server."),
  ).toBeVisible();
  await expect(page.getByText("Not offered by this server")).toHaveCount(0);

  // 501 still renders the generic fleet unavailable state, not station-not-found.
  const unsupportedId = "00000000-0000-0000-0000-000000000001";
  await page.route(
    (url) => url.pathname === `/api/v1/stations/${unsupportedId}`,
    (route) =>
      route.fulfill({
        status: 501,
        contentType: "application/problem+json",
        body: JSON.stringify({
          type: "about:blank",
          title: "Not Implemented",
          status: 501,
          code: "not_implemented",
        }),
      }),
  );
  await page.goto(`/stations/${unsupportedId}`);
  await expect(page.getByText("Not offered by this server")).toBeVisible();
  await expect(page.getByText("Station not found")).toHaveCount(0);
});

test("the station detail page loads once without reactive request loops or effect errors", async ({
  page,
}) => {
  await playBack(page, fleet);
  let stationReads = 0;
  const pageErrors: string[] = [];
  const consoleErrors: string[] = [];

  page.on("pageerror", (error) => pageErrors.push(error.message));
  page.on("console", (message) => {
    if (message.type() === "error") consoleErrors.push(message.text());
  });
  page.on("request", (request) => {
    if (
      request.method() === "GET" &&
      new URL(request.url()).pathname === `/api/v1/stations/${healthy.id}`
    ) {
      stationReads += 1;
    }
  });

  await page.goto(`/stations/${healthy.id}`);

  // Wait 5 s (well below the 30 s REFRESH_MS polling interval): a reactive
  // loop either triggers effect_update_depth_exceeded or storms GET /stations/<id>.
  await page.waitForTimeout(5_000);
  expect(pageErrors).toEqual([]);
  expect(consoleErrors.filter((text) => text.includes("effect_update_depth_exceeded"))).toEqual([]);
  expect(stationReads).toBeLessThanOrEqual(2);
  await expect(page.getByTestId("fleet-station-detail")).toHaveAttribute("data-state", "ok");
});

test("the station token panel follows every page before deciding whether tokens exist", async ({
  page,
}) => {
  await playBack(page, fleet);
  const otherStationId = "01a24799-0000-7000-8000-000000000099";
  const makeOther = (pageIndex: number, count: number) =>
    Array.from({ length: count }, (_, idx) => ({
      id: `01a24799-000${pageIndex}-7000-8000-${String(idx + 1).padStart(12, "0")}`,
      name: `Other token ${pageIndex}-${idx + 1}`,
      token_prefix: `sft_o${pageIndex}${String(idx).padStart(2, "0")}`,
      station_id: otherStationId,
      created_at: clock.now,
      last_used_at: null,
    }));
  const targetToken = {
    id: "01a24799-9999-7000-8000-000000000001",
    name: "Third page token",
    token_prefix: "sft_pg3x",
    station_id: healthy.id,
    created_at: clock.now,
    last_used_at: null,
  };
  const cursors: Array<string | null> = [];

  await page.route(
    (url) => url.pathname === "/api/v1/station-tokens",
    async (route) => {
      if (route.request().method() !== "GET") {
        await route.fallback();
        return;
      }
      const cursor = new URL(route.request().url()).searchParams.get("cursor");
      cursors.push(cursor);
      if (cursor === null) {
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ items: makeOther(1, 100), next_cursor: "page-2" }),
        });
        return;
      }
      if (cursor === "page-2") {
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ items: makeOther(2, 100), next_cursor: "page-3" }),
        });
        return;
      }
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items: [targetToken], next_cursor: null }),
      });
    },
  );

  await page.goto(`/stations/${healthy.id}`);
  await expect(page.getByTestId("fleet-token-row")).toHaveCount(1);
  await expect(page.getByTestId("fleet-token-row").first()).toContainText("Third page token");
  await expect(page.getByTestId("fleet-token-row").first()).toContainText("sft_pg3x");
  await expect(page.getByTestId("fleet-tokens-none")).toHaveCount(0);
  expect(cursors).toEqual([null, "page-2", "page-3"]);
});
