// Fleet Console station lifecycle (ADR-0057 §2.7, package ND7 / pv7):
// - Field view hiding bench/delivered/retired stations while counting bench & on-the-way
// - Bench view (oldest first, unreported + reported with dual name, no silence alarm colour,
//   bench alerts marked not sent out)
// - On-the-way and retired cards and detail pages (board change, retired token lock, never `ok`)
// - Delivering (pre-click warnings, 5-minute refusal, success + back to bench)
// - Retiring (shared typed-name confirmation dialog, wrong/right name, 403/404/409/unreachable)
// - Group filter (client-side, >= 2 groups, ungrouped option, URL persistence)
// - Multi-page station listing, counts, and alert station names (`next_cursor` + page cap)
// - `station.duplicate` alert in English and German
// - Unknown future lifecycle value shown cleanly in field view and detail page
// - 320 px phone layout and German lifecycle labels without horizontal overflow
import { expect, type Page, test } from "@playwright/test";
import type { components } from "../src/lib/api/fleet-schema.d.ts";
import { onPhone, playBack, type Schemas } from "./api.ts";
import {
  benchReported,
  benchStallAlert,
  benchSwitchedOff,
  benchTroubled,
  benchUnreported,
  degraded,
  deliveredStation,
  duplicateAlert,
  fleet,
  healthy,
  healthyToken,
  retiredStation,
  retiredUnreported,
  silent,
  silentAlert,
} from "./fleet.ts";

type FleetSchemas = components["schemas"];

function listParam(url: URL, name: string): string[] {
  return url.searchParams
    .getAll(name)
    .flatMap((value) => value.split(","))
    .filter((value) => value !== "");
}

function sessionOf(role: Schemas["Role"]): Schemas["Session"] {
  return {
    id: "01a24799-0000-7000-8000-000000000201",
    user: {
      id: "01a24799-0000-7000-8000-000000000202",
      username: `fleet-${role}`,
      display_name: `Fleet ${role}`,
      role,
      active: true,
      language: "en",
      totp_enabled: false,
      created_at: "2026-12-01T10:00:00Z",
      last_login_at: "2026-12-05T18:00:00Z",
    },
    auth_method: "password",
    created_at: "2026-12-05T09:00:00Z",
    last_used_at: "2026-12-05T18:30:00Z",
    expires_at: "2026-12-19T09:00:00Z",
    current: true,
    client: { user_agent: "Firefox 132 on Linux", ip: "198.51.100.10" },
  };
}

/** Installs lifecycle-, state-, and cursor-aware fleet routes matching `stations.py`. */
async function mountFleet(
  page: Page,
  {
    stations,
    alerts = [silentAlert],
    tokens = [healthyToken],
    pageSize = 100,
    info = fleet["/info"],
    extraAlso = {},
  }: {
    stations: FleetSchemas["FleetStation"][];
    alerts?: FleetSchemas["FleetAlert"][];
    tokens?: FleetSchemas["StationToken"][];
    pageSize?: number;
    info?: Record<string, unknown>;
    extraAlso?: Record<string, unknown>;
  },
): Promise<{ stationRequests: URL[]; timelineRequests: URL[] }> {
  const stationRequests: URL[] = [];
  const timelineRequests: URL[] = [];

  const stationById = new Map(stations.map((station) => [station.id, station]));
  const also: Record<string, unknown> = {
    ...fleet,
    "/info": info,
    "/alerts": { items: alerts, next_cursor: null },
    "/station-tokens": { items: tokens, next_cursor: null },
    ...extraAlso,
  };
  for (const station of stations) {
    also[`/stations/${station.id}`] = station;
    also[`/stations/${station.id}/stats/detections/timeline`] = station.report
      ?.detection_timeline ?? {
      bucket: "day",
      timezone: "UTC",
      items: [],
    };
  }
  await playBack(page, also);

  await page.route(
    (url) => url.pathname === "/api/v1/stations",
    async (route) => {
      if (route.request().method() !== "GET") {
        await route.fallback();
        return;
      }
      const url = new URL(route.request().url());
      stationRequests.push(url);
      const lifecycles = listParam(url, "lifecycle");
      const states = listParam(url, "state");
      const filtered = stations.filter((station) => {
        const matchesLifecycle =
          lifecycles.length === 0
            ? station.first_report_at !== null
            : lifecycles.includes(station.lifecycle ?? "reporting");
        const matchesState = states.length === 0 || states.includes(station.state);
        return matchesLifecycle && matchesState;
      });
      const cursor = url.searchParams.get("cursor");
      const offset = cursor === null ? 0 : Number(cursor.replace(/^p:/, ""));
      const slice = filtered.slice(offset, offset + pageSize);
      const next = offset + pageSize < filtered.length ? `p:${offset + pageSize}` : null;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items: slice, next_cursor: next }),
      });
    },
  );

  await page.route(
    (url) => /^\/api\/v1\/stations\/[^/]+\/stats\/detections\/timeline$/.test(url.pathname),
    async (route) => {
      timelineRequests.push(new URL(route.request().url()));
      const id = route.request().url().split("/stations/")[1]?.split("/")[0] ?? "";
      const station = stationById.get(id);
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(
          station?.report?.detection_timeline ?? { bucket: "day", timezone: "UTC", items: [] },
        ),
      });
    },
  );

  await page.route(
    (url) => url.pathname === "/api/v1/alerts",
    async (route) => {
      if (route.request().method() !== "GET") {
        await route.fallback();
        return;
      }
      const url = new URL(route.request().url());
      const states = listParam(url, "state");
      const stationIds = listParam(url, "station_id");
      const filtered = alerts.filter(
        (alert) =>
          (states.length === 0 || states.includes(alert.state)) &&
          (stationIds.length === 0 || stationIds.includes(alert.station_id)),
      );
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items: filtered, next_cursor: null }),
      });
    },
  );

  return { stationRequests, timelineRequests };
}

test("field view hides bench, delivered, and retired stations while counting bench and on-the-way", async ({
  page,
}) => {
  await mountFleet(page, {
    stations: [healthy, silent, benchUnreported, benchReported, deliveredStation, retiredStation],
  });

  await page.goto("/stations");
  await expect(page).not.toHaveURL(/[?&]lifecycle=/);

  // Field view shows only reporting stations, most in need first.
  const cards = page.getByTestId("fleet-station");
  await expect(cards).toHaveCount(2);
  await expect(cards.first()).toContainText(silent.name);
  await expect(cards.last()).toContainText(healthy.name);

  // Counts appear beside On the bench and On the way while field view is open.
  const lifecycle = page.getByTestId("fleet-lifecycle-filter");
  await expect(lifecycle.getByRole("radio", { name: /In the field/ })).toBeChecked();
  await expect(page.getByTestId("fleet-lifecycle-count-prepared")).toHaveText("2");
  await expect(page.getByTestId("fleet-lifecycle-count-delivered")).toHaveText("1");
  await expect(page.getByTestId("filter-station-state")).toBeVisible();

  // If the counts request fails, counts are omitted — never shown as 0.
  await page.route(
    (url) =>
      url.pathname === "/api/v1/stations" &&
      url.searchParams.get("lifecycle") === "prepared,delivered",
    (route) => route.abort(),
  );
  await page.reload();
  await expect(page.getByTestId("fleet-station")).toHaveCount(2);
  await expect(page.getByTestId("fleet-lifecycle-count-prepared")).toHaveCount(0);
  await expect(page.getByTestId("fleet-lifecycle-count-delivered")).toHaveCount(0);
});

test("bench view lists oldest first with unreported and reported cards, dual names, no silence alarm, and unsent alert note", async ({
  page,
}) => {
  const silentLookingBench: FleetSchemas["FleetStation"] = {
    ...benchReported,
    state: "silent",
    silent_since: benchReported.last_report_at,
  };
  const { timelineRequests } = await mountFleet(page, {
    stations: [healthy, benchTroubled, silentLookingBench, benchUnreported],
    alerts: [benchStallAlert, duplicateAlert],
  });

  await page.goto("/stations");
  await page.getByTestId("fleet-lifecycle-filter").getByText("On the bench").click();
  await expect(page).toHaveURL(/[?&]lifecycle=prepared\b/);
  // State filter is offered in field view only.
  await expect(page.getByTestId("filter-station-state")).toHaveCount(0);

  // Survives reload.
  await page.reload();
  await expect(
    page.getByTestId("fleet-lifecycle-filter").getByRole("radio", { name: /On the bench/ }),
  ).toBeChecked();

  const cards = page.getByTestId("fleet-station");
  await expect(cards).toHaveCount(3);

  // Oldest registered first: benchUnreported (48h) -> benchReported (12h) -> benchTroubled (4h).
  const first = cards.nth(0);
  await expect(first.getByRole("heading")).toHaveText("Heide 01");
  await expect(first).toContainText("Has not reported yet");
  await expect(first).toContainText("Registered 2 days ago");
  await expect(first.locator('[data-tone="danger"]')).toHaveCount(0);

  // Reported bench card shows registered_name first, reported name second, clock, version, mics, and never silence red.
  const second = cards.nth(1);
  await expect(second.getByRole("heading")).toHaveText("Heide 02");
  await expect(second.getByTestId("fleet-station-secondary-name")).toHaveText(
    "Reported as: Silvasonic Station",
  );
  await expect(second).toContainText("1 of 1 microphones");
  await expect(second).toContainText("Synchronised");
  await expect(second).toContainText("0.11.4");
  await expect(second).toContainText("b · Accepted");
  await expect(second.getByTestId("fleet-station-silent")).toHaveCount(0);
  await expect(second.locator('[data-tone="danger"]')).toHaveCount(0);

  // Fleet alerts list marks bench alerts as not sent out and shows station.duplicate with serials and explanation.
  const alerts = page.getByTestId("fleet-alert");
  await expect(alerts).toHaveCount(2);
  const benchAlertRow = alerts.filter({ hasText: "Heide 03" });
  await expect(benchAlertRow.getByTestId("fleet-alert-not-sent")).toHaveText(
    "On the bench — not sent out",
  );
  const dupAlertRow = alerts.filter({ hasText: "Two devices are using this station's identity" });
  await expect(dupAlertRow).toContainText("10000000aaaa1111");
  await expect(dupAlertRow).toContainText("10000000bbbb2222");
  await expect(dupAlertRow).toContainText("10 min. ago");
  await expect(dupAlertRow).toContainText("copied medium");

  // Unreported station detail page renders without empty panels and without requesting timeline.
  await first.getByRole("link", { name: "Heide 01" }).click();
  await expect(page).toHaveURL(new RegExp(`/stations/${benchUnreported.id}$`));
  await expect(page.getByTestId("fleet-detail-lifecycle")).toHaveText("On the bench");
  await expect(page.getByTestId("fleet-detail-unreported")).toBeVisible();
  await expect(page.getByTestId("fleet-detail-status")).toContainText("heide");
  await expect(page.getByTestId("fleet-detail-status")).toContainText("Heide 01");
  await expect(page.getByTestId("fleet-detail-microphones")).toHaveCount(0);
  await expect(page.getByTestId("fleet-detail-storage")).toHaveCount(0);
  await expect(page.getByTestId("fleet-detail-timeline")).toHaveCount(0);
  await expect(page.getByTestId("fleet-detail-alerts")).toHaveCount(0);
  expect(timelineRequests).toEqual([]);
});

test("group filter appears at two groups, filters loaded list without extra requests, and supports ungrouped stations", async ({
  page,
}) => {
  const fieldHeide: FleetSchemas["FleetStation"] = { ...healthy, group: "heide" };
  const fieldUngrouped: FleetSchemas["FleetStation"] = { ...silent, group: null };
  const { stationRequests } = await mountFleet(page, {
    stations: [fieldHeide, fieldUngrouped, degraded],
  });

  await page.goto("/stations");
  await expect(page.getByTestId("fleet-station")).toHaveCount(3);
  const groupSelect = page.getByTestId("filter-station-group");
  await expect(groupSelect).toBeVisible();

  const requestsBeforeFilter = stationRequests.length;
  await groupSelect.selectOption("heide");
  await expect(page).toHaveURL(/[?&]group=heide\b/);
  await expect(page.getByTestId("fleet-station")).toHaveCount(1);
  await expect(page.getByTestId("fleet-station").first()).toContainText(healthy.name);
  expect(stationRequests.length).toBe(requestsBeforeFilter);

  // Select ungrouped stations and verify reload keeps it.
  await groupSelect.selectOption("_none");
  await expect(page).toHaveURL(/[?&]group=_none\b/);
  await expect(page.getByTestId("fleet-station")).toHaveCount(2);
  await page.reload();
  await expect(page.getByTestId("filter-station-group")).toHaveValue("_none");
  await expect(page.getByTestId("fleet-station")).toHaveCount(2);
});

test("delivering shows pre-click warnings, handles the five-minute refusal, and succeeds with link back to bench", async ({
  page,
}) => {
  let current: FleetSchemas["FleetStation"] = { ...benchTroubled };
  let patchAttempt = 0;

  await mountFleet(page, {
    stations: [current],
    alerts: [benchStallAlert],
  });
  await page.route(
    (url) => url.pathname === `/api/v1/stations/${benchTroubled.id}`,
    async (route) => {
      if (route.request().method() === "GET") {
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify(current),
        });
        return;
      }
      if (route.request().method() === "PATCH") {
        patchAttempt += 1;
        expect(route.request().headers()["x-silvasonic-csrf"]).toBe("1");
        expect(route.request().postDataJSON()).toEqual({ lifecycle: "delivered" });
        if (patchAttempt === 1) {
          await route.fulfill({
            status: 409,
            contentType: "application/problem+json",
            body: JSON.stringify({
              type: "https://docs.silvasonic.de/api/problems#station_recently_reported",
              title: "Conflict",
              status: 409,
              code: "station_recently_reported",
              detail:
                "A station that reported within the last five minutes cannot be marked delivered.",
            }),
          });
          return;
        }
        current = { ...current, lifecycle: "delivered" };
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify(current),
        });
        return;
      }
      await route.fallback();
    },
  );

  await page.goto(`/stations/${benchTroubled.id}`);

  // Pre-click warnings name incomplete microphones and open critical alert without disabling the button.
  const warnings = page.getByTestId("fleet-deliver-warnings");
  await expect(warnings).toContainText("1 of 2 expected microphones");
  await expect(warnings).toContainText("1 open critical alert");
  const deliverBtn = page.getByTestId("fleet-deliver-action");
  await expect(deliverBtn).toBeEnabled();

  // First click gets the five-minute refusal.
  await deliverBtn.click();
  await expect(page.getByTestId("fleet-deliver-error")).toContainText(
    "Switch the station off and wait five minutes",
  );

  // Second click succeeds, updates state to On the way, scrolls the notice into view, and links back to the bench list.
  await deliverBtn.click();
  await expect(page.getByTestId("fleet-detail-lifecycle")).toHaveText("On the way");
  await expect(page.getByTestId("fleet-deliver-panel")).toHaveCount(0);
  await expect(page.getByTestId("fleet-delivered-notice")).toContainText("Heide 03");
  await expect(page.getByTestId("fleet-delivered-notice")).toBeInViewport();
  await expect(page.getByTestId("fleet-back-to-bench")).toBeInViewport();
  await expect(page.getByTestId("fleet-back-to-bench")).toHaveAttribute(
    "href",
    "/stations?lifecycle=prepared",
  );
  await expect(page.getByTestId("fleet-detail-delivered-note")).toContainText(
    "Alarms begin with the first report from the field.",
  );
});

test("retiring requires typing the exact name, explains what stops, revokes tokens, and locks token creation", async ({
  page,
}) => {
  let current: FleetSchemas["FleetStation"] = { ...healthy };
  let tokens: FleetSchemas["StationToken"][] = [healthyToken];
  const patchRequests: unknown[] = [];

  await mountFleet(page, { stations: [current], tokens });
  await page.route(
    (url) => url.pathname === `/api/v1/stations/${healthy.id}`,
    async (route) => {
      if (route.request().method() === "GET") {
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify(current),
        });
        return;
      }
      if (route.request().method() === "PATCH") {
        patchRequests.push(route.request().postDataJSON());
        current = { ...current, lifecycle: "retired" };
        tokens = [];
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify(current),
        });
        return;
      }
      await route.fallback();
    },
  );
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
      await route.fallback();
    },
  );

  await page.goto(`/stations/${healthy.id}`);
  await expect(page.getByTestId("fleet-retire-panel")).toBeVisible();
  await page.getByTestId("fleet-retire-open").click();

  const dialog = page.getByTestId("fleet-retire-dialog");
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText("Reports are refused");
  await expect(dialog).toContainText("station tokens end");
  await expect(dialog).toContainText("no further alarms");
  await expect(dialog).toContainText("name stays taken until the station is removed");

  // Wrong name keeps confirm disabled and sends nothing.
  const input = dialog.getByTestId("fleet-retire-confirm-input");
  const confirm = dialog.getByTestId("fleet-retire-confirm");
  await input.fill("Wrong Name");
  await expect(confirm).toBeDisabled();
  await input.press("Enter");
  await page.waitForTimeout(200);
  expect(patchRequests).toEqual([]);

  // Exact name retires the station.
  await input.fill(healthy.name);
  await expect(confirm).toBeEnabled();
  await confirm.click();

  expect(patchRequests).toEqual([{ lifecycle: "retired" }]);
  await expect(page.getByTestId("fleet-retired-notice")).toBeVisible();
  await expect(page.getByTestId("fleet-retired-notice")).toBeInViewport();
  await expect(page.getByTestId("fleet-detail-lifecycle")).toHaveText("Retired");
  await expect(page.getByTestId("fleet-station-detail")).toHaveAttribute("data-state", "retired");
  await expect(page.getByTestId("fleet-retire-panel")).toHaveCount(0);
  await expect(page.getByTestId("fleet-remove-panel")).toBeVisible();
  await expect(page.getByTestId("fleet-token-create")).toHaveCount(0);
  await expect(page.getByTestId("fleet-tokens-retired")).toContainText(
    "no new tokens can be created",
  );
});

test("retired station card is quiet and never ok, and detail page shows board change and blocks token creation", async ({
  page,
}) => {
  await mountFleet(page, {
    stations: [healthy, deliveredStation, retiredStation],
    tokens: [],
  });

  await page.goto("/stations?lifecycle=delivered");
  const deliveredCard = page.getByTestId("fleet-station").first();
  await expect(deliveredCard.getByRole("heading")).toHaveText("Moor 01");
  await expect(deliveredCard).toContainText("moor");
  await expect(deliveredCard).toContainText("Last seen on the bench");
  await expect(deliveredCard.getByTestId("fleet-delivered-alarms-note")).toHaveText(
    "Alarms begin with the first report from the field.",
  );

  await page.getByTestId("fleet-lifecycle-filter").getByText("Retired").click();
  await expect(page).toHaveURL(/[?&]lifecycle=retired\b/);
  const retiredCard = page.getByTestId("fleet-station").first();
  await expect(retiredCard).toHaveAttribute("data-state", "retired");
  await expect(retiredCard.getByRole("heading")).toHaveText("Wald Alt");
  await expect(retiredCard).toContainText("moor");
  await expect(retiredCard).not.toContainText("In order");
  await expect(retiredCard.locator('[data-tone="success"]')).toHaveCount(0);
  await expect(retiredCard.locator('[data-tone="warning"]')).toHaveCount(0);
  await expect(retiredCard.locator('[data-tone="danger"]')).toHaveCount(0);

  await retiredCard.getByRole("link", { name: "Wald Alt" }).click();
  await expect(page).toHaveURL(new RegExp(`/stations/${retiredStation.id}$`));
  await expect(page.getByTestId("fleet-detail-lifecycle")).toHaveText("Retired");
  await expect(page.getByTestId("fleet-detail-status")).toContainText("10000000abcd1234");
  await expect(page.getByTestId("fleet-detail-status")).toContainText("Board changed");
  await expect(page.getByTestId("fleet-detail-status")).toContainText("moor");
  await expect(page.getByTestId("fleet-detail-status")).toContainText("Wald Alt");
  await expect(page.getByTestId("fleet-token-create")).toHaveCount(0);
  await expect(page.getByTestId("fleet-tokens-retired")).toBeVisible();
  await expect(page.getByTestId("fleet-retire-panel")).toHaveCount(0);
  await expect(page.getByTestId("fleet-deliver-panel")).toHaveCount(0);
});

test("multi-page fleet follows next_cursor for stations, counts, and alert station names", async ({
  page,
}) => {
  const page2Station: FleetSchemas["FleetStation"] = {
    ...degraded,
    id: "01a24785-0000-7000-8000-000000000099",
    name: "Zypressenweg",
  };
  const page2Alert: FleetSchemas["FleetAlert"] = {
    ...silentAlert,
    id: "01a24786-0000-7000-8000-000000000099",
    station_id: page2Station.id,
  };
  const { stationRequests } = await mountFleet(page, {
    // 2 reporting + 1 retired across pageSize=2 forces a second page for GET /stations.
    // 2 prepared + 1 delivered across pageSize=2 forces a second page for counts.
    stations: [
      healthy,
      retiredStation,
      page2Station,
      benchUnreported,
      benchReported,
      deliveredStation,
    ],
    alerts: [page2Alert],
    pageSize: 2,
  });

  await page.goto("/stations");
  // Both reporting stations (page 1 and page 2) appear whole with no cut note.
  await expect(page.getByTestId("fleet-station")).toHaveCount(2);
  await expect(page.getByTestId("fleet-stations")).toContainText("Zypressenweg");
  await expect(page.getByTestId("fleet-stations-cut")).toHaveCount(0);
  // Counts also followed page 2 of prepared,delivered.
  await expect(page.getByTestId("fleet-lifecycle-count-prepared")).toHaveText("2");
  await expect(page.getByTestId("fleet-lifecycle-count-delivered")).toHaveText("1");
  // Alert for page-2 station resolved its name.
  await expect(page.getByTestId("fleet-alert").first()).toContainText("Zypressenweg");
  expect(stationRequests.some((url) => url.searchParams.get("cursor") === "p:2")).toBe(true);
});

test("an unknown future lifecycle shows in the field view with its state and raw value", async ({
  page,
}) => {
  // Construct a valid FleetStation first, then serialize a future lifecycle value on the wire.
  const baseStation: FleetSchemas["FleetStation"] = {
    ...healthy,
    id: "01a24788-0000-7000-8000-000000000001",
    name: "Future Feld",
  };
  const wireStation = { ...baseStation, lifecycle: "calibrating" };

  await playBack(page, {
    ...fleet,
    "/alerts": { items: [], next_cursor: null },
  });
  await page.route(
    (url) => url.pathname === "/api/v1/stations",
    async (route) => {
      const url = new URL(route.request().url());
      const lifecycles = listParam(url, "lifecycle");
      const items = lifecycles.length === 0 ? [wireStation] : [];
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items, next_cursor: null }),
      });
    },
  );
  await page.route(
    (url) => url.pathname === `/api/v1/stations/${baseStation.id}`,
    async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(wireStation),
      });
    },
  );
  await page.route(
    (url) => url.pathname === `/api/v1/stations/${baseStation.id}/stats/detections/timeline`,
    async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(healthy.report.detection_timeline),
      });
    },
  );

  await page.goto("/stations");
  const card = page.getByTestId("fleet-station");
  await expect(card).toHaveCount(1);
  await expect(card).toContainText("Future Feld");
  await expect(card).toContainText("In order");
  await expect(card.getByTestId("fleet-station-lifecycle")).toHaveText("calibrating");

  await card.getByRole("link", { name: "Future Feld" }).click();
  await expect(page).toHaveURL(new RegExp(`/stations/${baseStation.id}$`));
  await expect(page.getByTestId("fleet-detail-lifecycle")).toHaveText("calibrating");
  await expect(page.getByTestId("fleet-detail-status")).toContainText("calibrating");
});

test("deliver and retire controls respect admin access (writes_enabled and roles)", async ({
  page,
}) => {
  await mountFleet(page, {
    stations: [benchReported],
    info: { ...fleet["/info"], auth_methods: ["password"], writes_enabled: true },
    extraAlso: { "/auth/session": sessionOf("operator") },
  });
  const sessionResp = page.waitForResponse(
    (res) => new URL(res.url()).pathname === "/api/v1/auth/session",
  );
  await page.goto(`/stations/${benchReported.id}`);
  await sessionResp;
  await expect(page.getByTestId("fleet-deliver-panel")).toHaveCount(0);
  await expect(page.getByTestId("fleet-retire-panel")).toHaveCount(0);
});

test("M1: alert drops the 'not sent out' note after a delivered station starts reporting in the field", async ({
  page,
}) => {
  let currentStations: FleetSchemas["FleetStation"][] = [deliveredStation];
  let currentAlerts: FleetSchemas["FleetAlert"][] = [];

  await playBack(page, {
    ...fleet,
    "/alerts": { items: [], next_cursor: null },
  });
  await page.route(
    (url) => url.pathname === "/api/v1/stations",
    async (route) => {
      const url = new URL(route.request().url());
      const lifecycles = listParam(url, "lifecycle");
      const states = listParam(url, "state");
      const items = currentStations.filter((station) => {
        const matchesLifecycle =
          lifecycles.length === 0
            ? station.first_report_at !== null
            : lifecycles.includes(station.lifecycle ?? "reporting");
        const matchesState = states.length === 0 || states.includes(station.state);
        return matchesLifecycle && matchesState;
      });
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items, next_cursor: null }),
      });
    },
  );
  await page.route(
    (url) => url.pathname === "/api/v1/alerts",
    async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items: currentAlerts, next_cursor: null }),
      });
    },
  );

  await page.goto("/stations?lifecycle=delivered");
  await expect(page.getByTestId("fleet-station")).toHaveCount(1);
  await expect(page.getByTestId("fleet-lifecycle-count-delivered")).toHaveText("1");

  // Station arrives in the field, transitions to `reporting`, and raises a critical alert.
  currentStations = [
    {
      ...deliveredStation,
      name: "Moor 01 Feld",
      lifecycle: "reporting",
      state: "error",
      alerts: { critical_count: 1, warning_count: 0 },
    },
  ];
  currentAlerts = [
    {
      ...benchStallAlert,
      id: "01a24783-9999-7000-8000-000000000001",
      station_id: deliveredStation.id,
    },
  ];

  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(page.getByTestId("fleet-lifecycle-count-delivered")).toHaveText("0");
  const alertRow = page.getByTestId("fleet-alert").first();
  await expect(alertRow).toBeVisible();
  await expect(alertRow.getByTestId("fleet-alert-not-sent")).toHaveCount(0);
  await expect(alertRow).toContainText("Moor 01 Feld");
});

test("M2: empty field view does not say 'No station has reported yet' when bench or retired stations exist", async ({
  page,
}) => {
  await mountFleet(page, {
    stations: [benchReported],
    alerts: [],
  });
  await page.goto("/stations");
  await expect(page.getByTestId("fleet-lifecycle-count-prepared")).toHaveText("1");
  await expect(page.getByText("No station in the field")).toBeVisible();
  await expect(page.getByText("No station has reported yet")).toHaveCount(0);

  // Entirely retired fleet also shows "No station in the field".
  await page.unrouteAll();
  await mountFleet(page, {
    stations: [retiredStation],
    alerts: [],
  });
  await page.reload();
  await expect(page.getByText("No station in the field")).toBeVisible();
  await expect(page.getByText("No station has reported yet")).toHaveCount(0);
});

test("L3: page-cap notice still appears when 20 loaded pages contain zero matching field stations", async ({
  page,
}) => {
  const retiredPages = Array.from({ length: 21 }, (_, idx) => ({
    ...retiredStation,
    id: `01a24799-0000-7000-8000-${String(idx + 1).padStart(12, "0")}`,
    name: `Retired ${idx + 1}`,
  }));
  const { stationRequests } = await mountFleet(page, {
    stations: retiredPages,
    alerts: [],
    pageSize: 1,
  });

  await page.goto("/stations");
  await expect(page.getByTestId("fleet-station")).toHaveCount(0);
  await expect(page.getByTestId("fleet-stations-cut")).toBeVisible();
  await expect(page.getByTestId("fleet-stations-cut")).toContainText("20");
  const fieldPages = stationRequests.filter((url) => !url.searchParams.has("lifecycle"));
  expect(fieldPages).toHaveLength(20);
});

test("L2: a station retired before its first report is not told to wait for a report", async ({
  page,
}) => {
  const { timelineRequests } = await mountFleet(page, {
    stations: [retiredUnreported],
    alerts: [],
    tokens: [],
  });

  await page.goto(`/stations/${retiredUnreported.id}`);
  await expect(page.getByTestId("fleet-detail-lifecycle")).toHaveText("Retired");
  const unreported = page.getByTestId("fleet-detail-unreported");
  await expect(unreported).toContainText("retired before it ever reported");
  await expect(unreported).not.toContainText("once the first report arrives");
  await expect(page.getByTestId("fleet-detail-microphones")).toHaveCount(0);
  await expect(page.getByTestId("fleet-detail-storage")).toHaveCount(0);
  await expect(page.getByTestId("fleet-detail-timeline")).toHaveCount(0);
  await expect(page.getByTestId("fleet-token-create")).toHaveCount(0);
  expect(timelineRequests).toEqual([]);
});

test("L4: a bench device switched off for weeks shows last reported with a hollow dot, never green or red", async ({
  page,
}) => {
  await mountFleet(page, {
    stations: [benchSwitchedOff, benchReported],
    alerts: [],
  });

  await page.goto("/stations?lifecycle=prepared");
  const cards = page.getByTestId("fleet-station");
  await expect(cards).toHaveCount(2);

  // Switched-off bench station (server sends state: "ok" with 21-day-old last_report_at) is quiet, not green or red, and marks its facts as last reported (L4 / L2-r2).
  const switchedOffCard = cards.nth(0);
  await expect(switchedOffCard.getByRole("heading")).toHaveText("Heide Alt");
  await expect(switchedOffCard).toContainText("Last reported: In order");
  await expect(switchedOffCard).toContainText("Last reported: 1 of 1 microphones");
  await expect(switchedOffCard).toContainText("Last reported: Synchronised");
  await expect(switchedOffCard.locator('[data-tone="unknown"]')).toHaveCount(1);
  await expect(switchedOffCard.locator('[data-tone="success"]')).toHaveCount(0);
  await expect(switchedOffCard.locator('[data-tone="danger"]')).toHaveCount(0);

  // Actively reporting bench station (2 min ago) shows live green dot.
  const activeCard = cards.nth(1);
  await expect(activeCard.getByRole("heading")).toHaveText("Heide 02");
  await expect(activeCard.locator('[data-tone="success"]')).toHaveCount(1);

  // Detail page for switched-off bench device also marks microphones as last reported with hollow dot.
  await switchedOffCard.getByRole("link", { name: "Heide Alt" }).click();
  await expect(page.getByTestId("fleet-station-detail")).toBeVisible();
  await expect(page.getByTestId("fleet-detail-microphones")).toContainText(
    "Last reported: Recording",
  );
  await expect(
    page.getByTestId("fleet-detail-microphones").locator('[data-tone="success"]'),
  ).toHaveCount(0);
});

test("R11: retiring shows localized refusal wording for 403 writes_disabled and 409 without server detail", async ({
  page,
}) => {
  const refusals = [
    {
      status: 403,
      code: "writes_disabled",
      title: "Forbidden",
      detail: "Server is read-only right now.",
      expected: "The fleet server does not accept changes right now.",
    },
    {
      status: 409,
      code: "station_retired",
      title: "Conflict",
      detail: "Station already retired on backend.",
      expected: "This station is already retired and cannot change its lifecycle.",
    },
  ];
  let idx = 0;

  await mountFleet(page, { stations: [healthy], alerts: [] });
  await page.route(
    (url) => url.pathname === `/api/v1/stations/${healthy.id}`,
    async (route) => {
      if (route.request().method() === "PATCH") {
        const refusal = refusals[idx++];
        await route.fulfill({
          status: refusal?.status ?? 500,
          contentType: "application/problem+json",
          body: JSON.stringify({
            type: `https://docs.silvasonic.de/api/problems#${refusal?.code ?? "internal_error"}`,
            title: refusal?.title ?? "Error",
            status: refusal?.status ?? 500,
            code: refusal?.code ?? "internal_error",
            detail: refusal?.detail,
          }),
        });
        return;
      }
      await route.fallback();
    },
  );

  await page.goto(`/stations/${healthy.id}`);
  for (const refusal of refusals) {
    await page.getByTestId("fleet-retire-open").click();
    const dialog = page.getByTestId("fleet-retire-dialog");
    await dialog.getByTestId("fleet-retire-confirm-input").fill(healthy.name);
    await dialog.getByTestId("fleet-retire-confirm").click();
    const error = page.getByTestId("fleet-retire-error");
    await expect(error).toHaveText(refusal.expected);
    await expect(error).not.toContainText(refusal.detail);
  }
});

test("M1-r2: switching between lifecycle views shows loading instead of a false empty state", async ({
  page,
}) => {
  let delayNextStations = false;
  let releaseDelayed: (() => void) | null = null;
  const all = [healthy, benchUnreported];

  await playBack(page, {
    ...fleet,
    "/alerts": { items: [], next_cursor: null },
  });
  await page.route(
    (url) => url.pathname === "/api/v1/stations",
    async (route) => {
      const url = new URL(route.request().url());
      const lifecycles = listParam(url, "lifecycle");
      const items = all.filter((station) =>
        lifecycles.length === 0
          ? station.first_report_at !== null
          : lifecycles.includes(station.lifecycle ?? "reporting"),
      );
      const isMainRead = lifecycles.length <= 1;
      if (delayNextStations && isMainRead) {
        delayNextStations = false;
        await new Promise<void>((resolve) => {
          releaseDelayed = resolve;
        });
      }
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items, next_cursor: null }),
      });
    },
  );

  // Field -> Bench (slow): while bench loads, must NOT flash "No station on the bench".
  await page.goto("/stations");
  await expect(page.getByTestId("fleet-station")).toHaveCount(1);
  await expect(page.getByTestId("fleet-lifecycle-count-prepared")).toHaveText("1");

  delayNextStations = true;
  await page.getByTestId("fleet-lifecycle-filter").getByText("On the bench").click();
  await expect.poll(() => releaseDelayed !== null).toBe(true);
  await expect(page.getByText("No station on the bench")).toHaveCount(0);
  await expect(page.getByTestId("fleet-station")).toHaveCount(0);
  (releaseDelayed as (() => void) | null)?.();
  releaseDelayed = null;
  await expect(page.getByTestId("fleet-station")).toHaveCount(1);
  await expect(page.getByTestId("fleet-station").first()).toContainText("Heide 01");

  // Bench -> Field (slow): while field loads, must NOT flash "No station in the field".
  delayNextStations = true;
  await page.getByTestId("fleet-lifecycle-filter").getByText("In the field").click();
  await expect.poll(() => releaseDelayed !== null).toBe(true);
  await expect(page.getByText("No station in the field")).toHaveCount(0);
  await expect(page.getByTestId("fleet-station")).toHaveCount(0);
  (releaseDelayed as (() => void) | null)?.();
  releaseDelayed = null;
  await expect(page.getByTestId("fleet-station")).toHaveCount(1);
  await expect(page.getByTestId("fleet-station").first()).toContainText(healthy.name);
});

test("L1-r2: hanging count reads clear the old badge once the timeout fires", async ({ page }) => {
  let hangCounts = false;
  await playBack(
    page,
    {
      ...fleet,
      "/alerts": { items: [], next_cursor: null },
    },
    { ticking: true },
  );
  await page.route(
    (url) => url.pathname === "/api/v1/stations",
    async (route) => {
      const url = new URL(route.request().url());
      const lifecycles = listParam(url, "lifecycle");
      if (lifecycles.includes("prepared") && lifecycles.includes("delivered")) {
        if (hangCounts) {
          // Never answer: wait until aborted/closed.
          await new Promise(() => {});
          return;
        }
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            items: [benchUnreported, benchReported, deliveredStation],
            next_cursor: null,
          }),
        });
        return;
      }
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items: [healthy], next_cursor: null }),
      });
    },
  );

  await page.goto("/stations");
  await expect(page.getByTestId("fleet-station")).toHaveCount(1);
  await expect(page.getByTestId("fleet-lifecycle-count-prepared")).toHaveText("2");
  await expect(page.getByTestId("fleet-lifecycle-count-delivered")).toHaveText("1");

  // Next poll round hangs on counts -> after 30 s timeout the old counts disappear (never kept).
  hangCounts = true;
  await page.clock.runFor(30_000);
  await page.clock.runFor(31_000);
  await expect(page.getByTestId("fleet-lifecycle-count-prepared")).toHaveCount(0);
  await expect(page.getByTestId("fleet-lifecycle-count-delivered")).toHaveCount(0);
  await expect(page.getByTestId("fleet-station")).toHaveCount(1);
});

test("L3-r2: retired station detail page mutes dropped reports, full storage bar, and live badges", async ({
  page,
}) => {
  const retiredWithFaults: FleetSchemas["FleetStation"] = {
    ...retiredStation,
    report: {
      ...retiredStation.report,
      dropped_count: 4,
      storage: {
        ...retiredStation.report.storage,
        used_percent: 88,
        retention_level: "critical",
      },
    },
  };
  await mountFleet(page, { stations: [retiredWithFaults], alerts: [], tokens: [] });

  await page.goto(`/stations/${retiredWithFaults.id}`);
  const detail = page.getByTestId("fleet-station-detail");
  await expect(detail).toHaveAttribute("data-state", "retired");

  // Dropped reports uses muted unknown tone (never warning).
  const dropped = detail.getByTestId("fleet-detail-dropped");
  await expect(dropped).toHaveAttribute("data-tone", "unknown");
  await expect(dropped.locator('[data-tone="warning"]')).toHaveCount(0);

  // Storage bar has no destructive/warning alarm colour and panels drop the live "Now" badge.
  await expect(detail.locator(".bg-destructive")).toHaveCount(0);
  await expect(detail.locator(".bg-warning")).toHaveCount(0);
  await expect(detail.locator(".bg-warning-soft")).toHaveCount(0);
  await expect(detail.locator('[data-follows="now"]')).toHaveCount(0);
});

test.describe("German and 320 px phone layout", () => {
  test.use({ locale: "de-DE" });

  test("four lifecycle choices speak German and do not overflow at 320 px", async ({
    browser,
  }, testInfo) => {
    test.skip(onPhone(testInfo.project.name), "runs dedicated 320 px phone context once");
    const context = await browser.newContext({
      viewport: { width: 320, height: 640 },
      hasTouch: true,
      isMobile: true,
      locale: "de-DE",
      timezoneId: "Europe/Berlin",
      baseURL: testInfo.project.use.baseURL,
    });
    const page = await context.newPage();
    try {
      await mountFleet(page, {
        stations: [healthy, benchUnreported, benchReported, deliveredStation, retiredStation],
        alerts: [duplicateAlert],
      });
      await page.goto("/stations");
      const lifecycle = page.getByTestId("fleet-lifecycle-filter");
      await expect(lifecycle).toContainText("Im Einsatz");
      await expect(lifecycle).toContainText("Am Arbeitsplatz");
      await expect(lifecycle).toContainText("Unterwegs");
      await expect(lifecycle).toContainText("Stillgelegt");
      await expect(page.getByTestId("fleet-alert").first()).toContainText(
        "Zwei Geräte nutzen die Kennung dieser Station",
      );

      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
      );
      expect(overflow).toBeLessThanOrEqual(0);
    } finally {
      await context.close();
    }
  });
});

test("the filters stay in the page and keep keyboard focus while another state loads", async ({
  page,
}) => {
  const grouped = [
    { ...healthy, group: "moor" },
    { ...silent, group: "heide" },
  ];
  await playBack(page, { ...fleet, "/alerts": { items: [], next_cursor: null } });
  let release: (() => void) | null = null;
  let hold = false;
  await page.route(
    (url) => url.pathname === "/api/v1/stations",
    async (route) => {
      const url = new URL(route.request().url());
      const states = listParam(url, "state");
      const items =
        listParam(url, "lifecycle").length > 0
          ? []
          : grouped.filter((item) => states.length === 0 || states.includes(item.state));
      if (hold && listParam(url, "lifecycle").length === 0) {
        await new Promise<void>((resolve) => {
          release = resolve;
        });
      }
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items, next_cursor: null }),
      });
    },
  );
  const state = page.getByTestId("filter-station-state");
  const group = page.getByTestId("filter-station-group");

  // All states -> out of contact: both filters stay while the answer is on its way.
  await page.goto("/stations");
  await expect(page.getByTestId("fleet-station")).toHaveCount(2);
  await expect(group).toBeVisible();
  await state.focus();
  hold = true;
  await state.selectOption("silent");
  await expect.poll(() => release !== null).toBe(true);
  await expect(page.getByTestId("fleet-station")).toHaveCount(0);
  await expect(group).toBeVisible();
  await expect(state).toBeFocused();
  hold = false;
  (release as (() => void) | null)?.();
  release = null;
  await expect(page.getByTestId("fleet-station")).toHaveCount(1);
  await expect(state).toBeFocused();

  // Back to all states: the select is neither removed nor replaced.
  hold = true;
  await state.selectOption("all");
  await expect.poll(() => release !== null).toBe(true);
  await expect(page.getByTestId("fleet-station")).toHaveCount(0);
  await expect(state).toBeFocused();
  hold = false;
  (release as (() => void) | null)?.();
  await expect(page.getByTestId("fleet-station")).toHaveCount(2);
  await expect(state).toBeFocused();
});

test("retiring a bench station confirms the name that was typed", async ({ page }) => {
  await mountFleet(page, { stations: [benchReported] });
  await page.route(
    (url) => url.pathname === `/api/v1/stations/${benchReported.id}`,
    async (route) => {
      if (route.request().method() !== "PATCH") return route.fallback();
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ ...benchReported, lifecycle: "retired" }),
      });
    },
  );
  await page.goto(`/stations/${benchReported.id}`);
  await page.getByTestId("fleet-retire-open").click();
  await page.getByTestId("fleet-retire-confirm-input").fill(benchReported.registered_name);
  await page.getByTestId("fleet-retire-confirm").click();
  await expect(page.getByTestId("fleet-retired-notice")).toContainText(
    benchReported.registered_name,
  );
});
