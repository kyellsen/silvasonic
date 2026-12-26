// The Console in front of a fleet server (ADR-0047 §2.7, console draft §4):
// the everyday view of the stations, the one most in need first, with the
// alerts open across all of them; and the addresses of the other app, which
// lead to the home of the one the server serves.
import { expect, type Page, type Route, test } from "@playwright/test";
import { clock, onPhone, playBack, recorded } from "./api.ts";
import {
  createdLongToken,
  degraded,
  fleet,
  healthy,
  LONG_TOKEN_SECRET,
  silent as silentStation,
} from "./fleet.ts";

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
  let fieldReads = 0;
  let countReads = 0;
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname !== "/api/v1/stations") return;
    if (url.searchParams.get("lifecycle") === "prepared,delivered") countReads += 1;
    else fieldReads += 1;
  });
  await page.goto("/stations");
  await expect(page.getByTestId("fleet-station")).toHaveCount(2);
  await expect.poll(() => fieldReads).toBe(1);
  await expect.poll(() => countReads).toBe(1);
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect.poll(() => fieldReads).toBe(2);
  await expect.poll(() => countReads).toBe(2);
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

// ---------------------------------------------------------------------------
// Console shell standard (gw6, web_interface_shell.md §2, §6, §7, §9, §10):
// both pages across phone (360x780) and desktop (1280x800, 1920x1080),
// light and dark colour schemes, English and German — checking overflow,
// header accessible names, theme toggle (`data-theme`), language switching,
// token wrapping, coarse-pointer 44 px targets, keyboard focus visibility,
// paired state words, and WCAG 2.1 text contrast.
// ---------------------------------------------------------------------------

const MIN_TOUCH_PX = 43.5;

const SHELL_COPY = {
  "en-US": {
    lang: "en",
    stationsTitle: "Stations",
    homeLink: "Silvasonic Console, to the stations",
    backToStations: "All stations",
    languageButton: "Language: English",
    toDark: "Switch to dark",
    toLight: "Switch to light",
    otherLanguageName: "Deutsch",
    otherLocale: "de-DE" as const,
    detailSyncWord: "Synchronised",
    tokensHeading: "Station tokens",
  },
  "de-DE": {
    lang: "de",
    stationsTitle: "Stationen",
    homeLink: "Silvasonic Konsole, zu den Stationen",
    backToStations: "Alle Stationen",
    languageButton: "Sprache: Deutsch",
    toDark: "Zu Dunkel wechseln",
    toLight: "Zu Hell wechseln",
    otherLanguageName: "English",
    otherLocale: "en-US" as const,
    detailSyncWord: "Synchronisiert",
    tokensHeading: "Stationstoken",
  },
} as const;

type MatrixLocale = keyof typeof SHELL_COPY;
type MatrixScheme = "light" | "dark";

const SHELL_VIEWPORTS = [
  {
    name: "phone",
    phone: true,
    viewport: { width: 360, height: 780 },
    hasTouch: true,
    isMobile: true,
  },
  {
    name: "desktop",
    phone: false,
    viewport: { width: 1280, height: 800 },
    hasTouch: false,
    isMobile: false,
  },
] as const;

async function settleLayout(page: Page): Promise<void> {
  await page.evaluate(async () => {
    if (document.fonts) await document.fonts.ready;
    await new Promise<void>((resolve) =>
      requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
    );
  });
}

async function measureOverflow(
  page: Page,
): Promise<{ docOver: number; mainOver: number; docSW: number; docCW: number }> {
  return page.evaluate(() => {
    const doc = document.documentElement;
    const main = document.querySelector("main");
    return {
      docOver: doc.scrollWidth - doc.clientWidth,
      mainOver: main ? main.scrollWidth - main.clientWidth : 0,
      docSW: doc.scrollWidth,
      docCW: doc.clientWidth,
    };
  });
}

async function sampleBodyLuminance(page: Page): Promise<{ bodyLum: number; cardLum: number }> {
  return page.evaluate(() => {
    const lum = (color: string): number => {
      const canvas = document.createElement("canvas");
      canvas.width = 1;
      canvas.height = 1;
      const ctx = canvas.getContext("2d", { willReadFrequently: true });
      if (!ctx) return 1;
      ctx.fillStyle = color;
      ctx.fillRect(0, 0, 1, 1);
      const [r = 255, g = 255, b = 255] = ctx.getImageData(0, 0, 1, 1).data;
      return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255;
    };
    const bodyBg = getComputedStyle(document.body).backgroundColor;
    const card = document.querySelector<HTMLElement>(
      '[data-testid="header"], [data-testid="phone-head"]',
    );
    const cardBg = card ? getComputedStyle(card).backgroundColor : bodyBg;
    return { bodyLum: lum(bodyBg), cardLum: lum(cardBg) };
  });
}

/**
 * In-browser WCAG 2.1 contrast and structural accessibility audit (replaces
 * axe-core offline): checks every visible enabled text element against its
 * composited ancestor background (>= 4.5:1 normal, >= 3:1 large), accessible
 * names on buttons/links, landmarks, and state-dot pairing with words.
 */
async function auditConsoleAccessibility(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    const findings: string[] = [];

    const shellHeads = document.querySelectorAll(
      '[data-testid="header"], [data-testid="phone-head"]',
    );
    if (shellHeads.length !== 1) {
      findings.push(`expected 1 shell header, found ${shellHeads.length}`);
    }
    if (document.querySelectorAll("main").length !== 1) {
      findings.push(`expected 1 <main>, found ${document.querySelectorAll("main").length}`);
    }
    if (document.querySelectorAll("h1").length !== 1) {
      findings.push(`expected 1 <h1>, found ${document.querySelectorAll("h1").length}`);
    }

    // Every visible button and link must carry a non-empty accessible name.
    for (const el of document.querySelectorAll("button, a[href]")) {
      const st = getComputedStyle(el);
      if (st.display === "none" || st.visibility === "hidden" || el.classList.contains("sr-only")) {
        continue;
      }
      const labelledBy = el.getAttribute("aria-labelledby");
      const name = (
        el.getAttribute("aria-label") ||
        (labelledBy ? (document.getElementById(labelledBy)?.textContent ?? "") : "") ||
        el.textContent ||
        ""
      ).trim();
      if (!name) {
        findings.push(`unnamed control: ${el.tagName.toLowerCase()} ${el.outerHTML.slice(0, 80)}`);
      }
    }

    // Every state dot must be hidden from AT and paired with words in its card/row.
    for (const dot of document.querySelectorAll("[data-tone]")) {
      if (dot.tagName === "SPAN" && dot.getAttribute("aria-hidden") !== "true") {
        findings.push("state dot missing aria-hidden=true");
      }
      const container = dot.closest("header, li, dl");
      if (!container || (container.textContent ?? "").trim().length === 0) {
        findings.push("state dot without adjacent words");
      }
    }
    for (const card of document.querySelectorAll('[data-testid="fleet-station"]')) {
      const link = card.querySelector("h2 a");
      const describedBy = link?.getAttribute("aria-describedby") ?? "";
      const descText = describedBy
        ? (document.getElementById(describedBy)?.textContent ?? "").trim()
        : "";
      if (!descText) {
        findings.push("station card link missing aria-describedby state words");
      }
    }

    // WCAG 2.1 text contrast audit over every visible, enabled DOM text node.
    const canvas = document.createElement("canvas");
    canvas.width = 1;
    canvas.height = 1;
    const ctx = canvas.getContext("2d", { willReadFrequently: true });
    if (!ctx) return findings;

    const chan = (v: number): number => {
      const s = v / 255;
      return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
    };
    const relLum = (r: number, g: number, b: number): number =>
      0.2126 * chan(r) + 0.7152 * chan(g) + 0.0722 * chan(b);

    const compositeBackground = (el: Element): [number, number, number] => {
      const chain: string[] = [];
      let cur: Element | null = el;
      while (cur) {
        const bg = getComputedStyle(cur).backgroundColor;
        if (bg && bg !== "transparent" && bg !== "rgba(0, 0, 0, 0)") chain.push(bg);
        cur = cur.parentElement;
      }
      ctx.clearRect(0, 0, 1, 1);
      ctx.fillStyle = "#ffffff";
      ctx.fillRect(0, 0, 1, 1);
      for (let i = chain.length - 1; i >= 0; i -= 1) {
        ctx.fillStyle = chain[i] ?? "transparent";
        ctx.fillRect(0, 0, 1, 1);
      }
      const [r = 255, g = 255, b = 255] = ctx.getImageData(0, 0, 1, 1).data;
      return [r, g, b];
    };

    const compositeForeground = (
      fgColor: string,
      bgRgb: [number, number, number],
    ): [number, number, number] => {
      ctx.clearRect(0, 0, 1, 1);
      ctx.fillStyle = `rgb(${bgRgb[0]}, ${bgRgb[1]}, ${bgRgb[2]})`;
      ctx.fillRect(0, 0, 1, 1);
      ctx.fillStyle = fgColor;
      ctx.fillRect(0, 0, 1, 1);
      const [r = 0, g = 0, b = 0] = ctx.getImageData(0, 0, 1, 1).data;
      return [r, g, b];
    };

    const seen = new Set<Element>();
    const skipTags = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "TITLE", "OPTION", "OPTGROUP"]);
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    let node = walker.nextNode();
    while (node) {
      if ((node.textContent ?? "").trim().length > 0 && node.parentElement) {
        const el = node.parentElement;
        if (!seen.has(el) && !skipTags.has(el.tagName)) {
          seen.add(el);
          if (
            !el.closest("[disabled], [aria-disabled='true'], svg, canvas, .sr-only") &&
            !el.classList.contains("sr-only")
          ) {
            const st = getComputedStyle(el);
            const rect = el.getBoundingClientRect();
            if (
              st.display !== "none" &&
              st.visibility !== "hidden" &&
              Number.parseFloat(st.opacity) > 0 &&
              rect.width > 0 &&
              rect.height > 0
            ) {
              const bgRgb = compositeBackground(el);
              const fgRgb = compositeForeground(st.color, bgRgb);
              const l1 = relLum(fgRgb[0], fgRgb[1], fgRgb[2]);
              const l2 = relLum(bgRgb[0], bgRgb[1], bgRgb[2]);
              const contrast = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
              const fontSize = Number.parseFloat(st.fontSize);
              const fontWeight = Number.parseInt(st.fontWeight, 10) || 400;
              const isLarge = fontSize >= 24 || (fontSize >= 18.66 && fontWeight >= 700);
              const threshold = isLarge ? 3.0 : 4.5;
              if (contrast < threshold) {
                const snippet = (el.textContent ?? "").trim().replace(/\s+/g, " ").slice(0, 32);
                findings.push(
                  `low contrast ${contrast.toFixed(2)}:1 (< ${threshold}:1) on <${el.tagName.toLowerCase()}> "${snippet}"`,
                );
              }
            }
          }
        }
      }
      node = walker.nextNode();
    }

    return findings;
  });
}

/** Checks every visible interactive control on a coarse-pointer phone hits >= 44 x 44 px. */
async function auditConsoleTouchTargets(page: Page): Promise<string[]> {
  return page.evaluate((threshold) => {
    const selector =
      'button, a[href], input:not([type="hidden"]), select, textarea, [role="radio"], [role="menuitemradio"]';
    const findings: string[] = [];

    for (const el of document.querySelectorAll(selector)) {
      const st = getComputedStyle(el);
      if (
        st.display === "none" ||
        st.visibility === "hidden" ||
        Number.parseFloat(st.opacity) === 0
      )
        continue;
      const srOnly = el.classList.contains("sr-only");
      const labelledInput =
        el instanceof HTMLInputElement &&
        (el.type === "checkbox" || el.type === "radio") &&
        el.labels !== null &&
        el.labels.length > 0;
      if (srOnly && !labelledInput) continue;

      const rect = el.getBoundingClientRect();
      if (!labelledInput && rect.width <= 2 && rect.height <= 2) continue;

      let effW = srOnly ? 0 : rect.width;
      let effH = srOnly ? 0 : rect.height;

      if (!srOnly) {
        for (const pseudo of ["::after", "::before"] as const) {
          const ps = getComputedStyle(el, pseudo);
          if (ps.content && ps.content !== "none" && ps.pointerEvents !== "none") {
            const pw = Number.parseFloat(ps.width);
            const ph = Number.parseFloat(ps.height);
            if (!Number.isNaN(pw) && pw > effW) effW = pw;
            if (!Number.isNaN(ph) && ph > effH) effH = ph;
          }
        }
      }

      if (labelledInput && el.labels) {
        for (const label of el.labels) {
          const lr = label.getBoundingClientRect();
          if (lr.width > effW) effW = lr.width;
          if (lr.height > effH) effH = lr.height;
        }
      }

      if (effW < threshold || effH < threshold) {
        const name = (el.getAttribute("aria-label") || el.textContent || "")
          .trim()
          .replace(/\s+/g, " ")
          .slice(0, 32);
        findings.push(
          `${el.tagName.toLowerCase()} "${name}": ${Math.round(effW * 10) / 10}x${Math.round(effH * 10) / 10}px`,
        );
      }
    }

    return findings;
  }, MIN_TOUCH_PX);
}

test.describe("Console shell across viewports, schemes and languages", () => {
  for (const vp of SHELL_VIEWPORTS) {
    for (const scheme of ["light", "dark"] as const satisfies readonly MatrixScheme[]) {
      for (const locale of ["en-US", "de-DE"] as const satisfies readonly MatrixLocale[]) {
        test(`${vp.name} (${vp.viewport.width}x${vp.viewport.height}), ${scheme}, ${locale}: header, overflow, theme, language and contrast`, async ({
          browser,
        }, testInfo) => {
          test.skip(
            onPhone(testInfo.project.name),
            "matrix runs dedicated phone and desktop contexts once",
          );
          const copy = SHELL_COPY[locale];
          const other = SHELL_COPY[copy.otherLocale];

          const context = await browser.newContext({
            viewport: vp.viewport,
            hasTouch: vp.hasTouch,
            isMobile: vp.isMobile,
            colorScheme: scheme,
            locale,
            timezoneId: "Europe/Berlin",
            baseURL: testInfo.project.use.baseURL,
          });
          const page = await context.newPage();

          try {
            await playBack(page, fleet);
            await page.route(
              (url) => url.pathname === "/api/v1/station-tokens",
              async (route) => {
                if (route.request().method() === "POST") {
                  const body = route.request().postDataJSON() as {
                    name: string;
                    station_id: string;
                  };
                  await route.fulfill({
                    status: 201,
                    contentType: "application/json",
                    body: JSON.stringify(createdLongToken(body.name, body.station_id)),
                  });
                  return;
                }
                await route.fallback();
              },
            );

            // 1. Stations list page (/stations)
            await page.goto("/stations");
            await expect(page.getByTestId("fleet-station")).toHaveCount(2);
            await settleLayout(page);

            const headTestId = vp.phone ? "phone-head" : "header";
            const head = page.getByTestId(headTestId);
            await expect(page.locator("[data-shell]")).toHaveAttribute(
              "data-shell",
              vp.phone ? "phone" : "wide",
            );
            await expect(head).toBeVisible();

            if (vp.phone) {
              await expect(page.getByTestId("header")).toHaveCount(0);
              await expect(page.getByTestId("fleet-back")).toHaveCount(0);
              await expect(page.getByTestId("phone-head-title")).toHaveText(copy.stationsTitle);
            } else {
              await expect(page.getByTestId("phone-head")).toHaveCount(0);
              const home = head.getByRole("link", { name: copy.homeLink });
              await expect(home).toBeVisible();
              await expect(home).toHaveAttribute("href", "/stations");
              // Station-only shell controls must not appear in the Console.
              for (const absent of [
                "station-menu",
                "range-control",
                "notifications",
                "menu",
                "inspector",
                "tab-bar",
              ]) {
                await expect(page.getByTestId(absent)).toHaveCount(0);
              }
            }

            // Accessible names of language menu and theme button in the active language.
            const expectedThemeLabel = scheme === "dark" ? copy.toLight : copy.toDark;
            await expect(head.getByRole("button", { name: copy.languageButton })).toBeVisible();
            await expect(head.getByRole("button", { name: expectedThemeLabel })).toBeVisible();

            // No horizontal overflow on /stations.
            const listOverflow = await measureOverflow(page);
            expect(
              listOverflow.docOver,
              `/stations doc overflow (${listOverflow.docSW}/${listOverflow.docCW})`,
            ).toBeLessThanOrEqual(0);
            expect(listOverflow.mainOver, "/stations main overflow").toBeLessThanOrEqual(0);

            // Computed surface reflects light vs dark colorScheme.
            const listSurface = await sampleBodyLuminance(page);
            if (scheme === "dark") {
              expect(listSurface.bodyLum).toBeLessThan(0.25);
              expect(listSurface.cardLum).toBeLessThan(0.3);
            } else {
              expect(listSurface.bodyLum).toBeGreaterThan(0.75);
            }

            // Desktop 1280x800 uses two columns of cards within the Station app's 1280 px max width.
            if (!vp.phone) {
              const layout = await page.evaluate(() => {
                const content = document.querySelector<HTMLElement>(
                  '[data-testid="console-content"]',
                );
                const cards = [
                  ...document.querySelectorAll<HTMLElement>('[data-testid="fleet-station"]'),
                ].map((el) => el.getBoundingClientRect());
                return {
                  contentWidth: content?.getBoundingClientRect().width ?? 0,
                  firstTop: cards[0]?.top ?? 0,
                  secondTop: cards[1]?.top ?? -1,
                  firstLeft: cards[0]?.left ?? 0,
                  secondLeft: cards[1]?.left ?? 0,
                };
              });
              expect(layout.contentWidth).toBeLessThanOrEqual(1280);
              expect(Math.abs(layout.firstTop - layout.secondTop)).toBeLessThanOrEqual(2);
              expect(layout.secondLeft).toBeGreaterThan(layout.firstLeft);
            }

            // WCAG contrast, landmarks, names, and state-dot word pairing on /stations.
            expect(await auditConsoleAccessibility(page)).toEqual([]);
            if (vp.phone) {
              expect(await auditConsoleTouchTargets(page)).toEqual([]);
            }

            // 2. Station detail page (/stations/<id>)
            await page.goto(`/stations/${healthy.id}`);
            await expect(page.getByTestId("fleet-station-detail")).toBeVisible();
            await settleLayout(page);

            if (vp.phone) {
              const back = head.getByRole("link", { name: copy.backToStations });
              await expect(back).toBeVisible();
              await expect(back).toHaveAttribute("href", "/stations");
              await expect(page.getByTestId("phone-head-title")).toHaveText(healthy.name);
            } else {
              await expect(page.getByTestId("fleet-back")).toBeVisible();
              const detailGrid = await page.evaluate(() => {
                const status = document
                  .querySelector('[data-testid="fleet-detail-status"]')
                  ?.getBoundingClientRect();
                const mics = document
                  .querySelector('[data-testid="fleet-detail-microphones"]')
                  ?.getBoundingClientRect();
                return {
                  statusTop: status?.top ?? 0,
                  micsTop: mics?.top ?? -1,
                  statusLeft: status?.left ?? 0,
                  micsLeft: mics?.left ?? 0,
                };
              });
              expect(Math.abs(detailGrid.statusTop - detailGrid.micsTop)).toBeLessThanOrEqual(2);
              expect(detailGrid.micsLeft).toBeGreaterThan(detailGrid.statusLeft);
            }

            const detailOverflow = await measureOverflow(page);
            expect(detailOverflow.docOver, "detail doc overflow").toBeLessThanOrEqual(0);
            expect(detailOverflow.mainOver, "detail main overflow").toBeLessThanOrEqual(0);

            // On a 360 px phone, creating a long token wraps instead of widening the page.
            if (vp.phone) {
              await page.getByTestId("fleet-token-name-input").fill("Phone-wrapping-token");
              await page.getByTestId("fleet-token-create").click();
              const secret = page.getByTestId("fleet-token-secret");
              await expect(secret).toHaveText(LONG_TOKEN_SECRET);
              await settleLayout(page);

              const afterTokenOverflow = await measureOverflow(page);
              expect(
                afterTokenOverflow.docOver,
                "detail overflow after showing long token secret",
              ).toBeLessThanOrEqual(0);
              const secretBox = await secret.evaluate((el) => {
                const r = el.getBoundingClientRect();
                const lh = Number.parseFloat(getComputedStyle(el).lineHeight) || 16;
                return { right: r.right, height: r.height, lineHeight: lh };
              });
              expect(secretBox.right).toBeLessThanOrEqual(vp.viewport.width + 1);
              expect(secretBox.height).toBeGreaterThan(secretBox.lineHeight * 1.4);
              expect(await auditConsoleTouchTargets(page)).toEqual([]);
            }

            expect(await auditConsoleAccessibility(page)).toEqual([]);

            // 3. Theme button flips `data-theme` and returns to automatic on the second click (§6).
            const html = page.locator("html");
            await expect(html).not.toHaveAttribute("data-theme", /.+/);
            const flipped: MatrixScheme = scheme === "dark" ? "light" : "dark";
            await head.getByRole("button", { name: expectedThemeLabel }).click();
            await expect(html).toHaveAttribute("data-theme", flipped);
            const flippedThemeLabel = flipped === "dark" ? copy.toLight : copy.toDark;
            await expect(head.getByRole("button", { name: flippedThemeLabel })).toBeVisible();
            const flippedSurface = await sampleBodyLuminance(page);
            if (flipped === "dark") {
              expect(flippedSurface.bodyLum).toBeLessThan(0.25);
            } else {
              expect(flippedSurface.bodyLum).toBeGreaterThan(0.75);
            }
            await head.getByRole("button", { name: flippedThemeLabel }).click();
            await expect(html).not.toHaveAttribute("data-theme", /.+/);
            await expect(head.getByRole("button", { name: expectedThemeLabel })).toBeVisible();

            // 4. Language menu changes visible text, <html lang> and header control accessible names.
            await head.getByRole("button", { name: copy.languageButton }).click();
            await page.getByRole("menuitemradio", { name: copy.otherLanguageName }).click();
            await expect(html).toHaveAttribute("lang", other.lang);
            await expect(page.getByTestId("fleet-detail-status")).toContainText(
              other.detailSyncWord,
            );
            await expect(page.getByTestId("fleet-detail-tokens")).toBeVisible();
            await expect(page.getByRole("heading", { name: other.tokensHeading })).toBeVisible();
            await expect(head.getByRole("button", { name: other.languageButton })).toBeVisible();
            await expect(
              head.getByRole("button", {
                name: scheme === "dark" ? other.toLight : other.toDark,
              }),
            ).toBeVisible();
            if (vp.phone) {
              await expect(head.getByRole("link", { name: other.backToStations })).toBeVisible();
            } else {
              await expect(head.getByRole("link", { name: other.homeLink })).toBeVisible();
            }
          } finally {
            await context.close();
          }
        });
      }
    }
  }
});

test("desktop 1920x1080 uses the Station app content width and every control shows keyboard focus", async ({
  page,
}, testInfo) => {
  test.skip(onPhone(testInfo.project.name), "desktop width and keyboard focus check");
  await page.setViewportSize({ width: 1920, height: 1080 });
  await playBack(page, {
    ...fleet,
    "/stations": { items: [healthy, silentStation, degraded], next_cursor: null },
  });

  await page.goto("/stations");
  await expect(page.getByTestId("fleet-station")).toHaveCount(3);
  await settleLayout(page);

  const metrics = await page.evaluate(() => {
    const content = document.querySelector<HTMLElement>('[data-testid="console-content"]');
    const rect = content?.getBoundingClientRect();
    const cards = [...document.querySelectorAll<HTMLElement>('[data-testid="fleet-station"]')].map(
      (el) => el.getBoundingClientRect(),
    );
    return {
      contentWidth: rect?.width ?? 0,
      contentLeft: rect?.left ?? 0,
      firstTop: cards[0]?.top ?? 0,
      secondTop: cards[1]?.top ?? -1,
      thirdTop: cards[2]?.top ?? 0,
      firstLeft: cards[0]?.left ?? 0,
      secondLeft: cards[1]?.left ?? 0,
    };
  });
  expect(metrics.contentWidth).toBeLessThanOrEqual(1280);
  expect(metrics.contentWidth).toBeGreaterThanOrEqual(1200);
  expect(metrics.contentLeft).toBeGreaterThan(250);
  expect(Math.abs(metrics.firstTop - metrics.secondTop)).toBeLessThanOrEqual(2);
  expect(metrics.secondLeft).toBeGreaterThan(metrics.firstLeft);
  expect(metrics.thirdTop).toBeGreaterThan(metrics.firstTop + 50);

  // Keyboard Tab reaches the skip link, header controls, alert filters, and station card links with visible focus.
  const focused: string[] = [];
  for (let i = 0; i < 10; i += 1) {
    await page.keyboard.press("Tab");
    const info = await page.evaluate(() => {
      const el = document.activeElement as HTMLElement | null;
      if (!el) return null;
      const indicator =
        el instanceof HTMLInputElement && el.classList.contains("sr-only") && el.labels?.[0]
          ? el.labels[0]
          : el;
      const st = getComputedStyle(indicator);
      const hasOutline = st.outlineStyle !== "none" && Number.parseFloat(st.outlineWidth) >= 2;
      const hasRing = st.boxShadow !== "none";
      const inCard = el.closest('[data-testid="fleet-station"]') !== null;
      return {
        tag: el.tagName.toLowerCase(),
        testid: el.getAttribute("data-testid") ?? (inCard ? "fleet-station-link" : ""),
        visibleFocus: hasOutline || hasRing,
      };
    });
    expect(info).not.toBeNull();
    if (info) {
      expect(
        info.visibleFocus,
        `Tab #${i + 1} (${info.tag} ${info.testid}) missing focus ring`,
      ).toBe(true);
      focused.push(`${info.tag}:${info.testid}`);
    }
  }
  expect(focused).toContain("a:console-home");
  expect(focused).toContain("button:theme-toggle");
  expect(focused).toContain("a:fleet-station-link");

  // Detail page also holds its two-column sections within 1280 px at 1920x1080.
  await page.goto(`/stations/${healthy.id}`);
  await expect(page.getByTestId("fleet-station-detail")).toBeVisible();
  await settleLayout(page);
  const detail = await page.evaluate(() => {
    const content = document.querySelector<HTMLElement>('[data-testid="console-content"]');
    const storageCard = document
      .querySelector('[data-testid="fleet-detail-storage"] [data-slot="card"]')
      ?.getBoundingClientRect();
    const timelineCard = document
      .querySelector('[data-testid="fleet-detail-timeline"]')
      ?.closest('[data-slot="card"]')
      ?.getBoundingClientRect();
    return {
      contentWidth: content?.getBoundingClientRect().width ?? 0,
      storageTop: storageCard?.top ?? 0,
      timelineTop: timelineCard?.top ?? -1,
      storageLeft: storageCard?.left ?? 0,
      timelineLeft: timelineCard?.left ?? 0,
    };
  });
  expect(detail.contentWidth).toBeLessThanOrEqual(1280);
  expect(Math.abs(detail.storageTop - detail.timelineTop)).toBeLessThanOrEqual(2);
  expect(detail.timelineLeft).toBeGreaterThan(detail.storageLeft);
});
