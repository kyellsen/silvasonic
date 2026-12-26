// Fleet Console (gw4):
// - R1: Alert history (active default, all & resolved in URL, start/end/resolution labels, pagination)
// - R2: Report fields on station page (software version, dropped reports with warning marking)
// - R3: Narrowing stations list by state in URL; timeline uses Stage 1's sole accepted bucket (`day`)
// - R4: Removing a station behind admin access check and typed-name confirmation dialog, with 403/404/409 refusals
import { expect, type Page, test } from "@playwright/test";
import type { components } from "../src/lib/api/fleet-schema.d.ts";
import { asked, playBack, type Schemas } from "./api.ts";
import {
  degraded,
  fleet,
  fleetAlertHistory,
  healthy,
  resolvedClearedAlert,
  resolvedNotExpectedAlert,
  resolvedSilentAlert,
  resolvedStalledAlert,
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
    id: "01a24799-0000-7000-8000-000000000101",
    user: {
      id: "01a24799-0000-7000-8000-000000000021",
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

/** Installs query-aware fleet routes for `/stations` and `/alerts` (filtering + pagination). */
async function mountHistoryRoutes(
  page: Page,
  {
    stations = [healthy, silent, degraded],
    alerts = fleetAlertHistory,
    pageSize = 2,
  }: {
    stations?: FleetSchemas["FleetStation"][];
    alerts?: FleetSchemas["FleetAlert"][];
    pageSize?: number;
  } = {},
): Promise<{
  stationRequests: URL[];
  alertRequests: URL[];
}> {
  const stationRequests: URL[] = [];
  const alertRequests: URL[] = [];

  await playBack(page, {
    ...fleet,
    "/stations": { items: stations, next_cursor: null },
    [`/stations/${degraded.id}`]: degraded,
    [`/stations/${degraded.id}/stats/detections/timeline`]: degraded.report.detection_timeline,
  });

  await page.route(
    (url) => url.pathname === "/api/v1/stations",
    async (route) => {
      if (route.request().method() !== "GET") {
        await route.fallback();
        return;
      }
      const url = new URL(route.request().url());
      stationRequests.push(url);
      const states = listParam(url, "state");
      const lifecycles = listParam(url, "lifecycle");
      const items = stations.filter((station) => {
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
      if (route.request().method() !== "GET") {
        await route.fallback();
        return;
      }
      const url = new URL(route.request().url());
      alertRequests.push(url);
      const states = listParam(url, "state");
      const stationIds = listParam(url, "station_id");
      const filtered = alerts.filter(
        (alert) =>
          (states.length === 0 || states.includes(alert.state)) &&
          (stationIds.length === 0 || stationIds.includes(alert.station_id)),
      );
      const cursor = url.searchParams.get("cursor");
      const offset = cursor === null ? 0 : Number(cursor.replace(/^offset:/, ""));
      const slice = filtered.slice(offset, offset + pageSize);
      const next = offset + pageSize < filtered.length ? `offset:${offset + pageSize}` : null;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items: slice, next_cursor: next }),
      });
    },
  );

  return { stationRequests, alertRequests };
}

test("R1: stations list defaults to active alerts, switches to all/resolved in the URL, shows resolution details and pages", async ({
  page,
}) => {
  const { alertRequests } = await mountHistoryRoutes(page, { pageSize: 2 });

  await page.goto("/stations");
  // Default view: active only, no ?alerts= in URL.
  await expect(page).not.toHaveURL(/[?&]alerts=/);
  const filterGroup = page.getByTestId("fleet-alerts-filter");
  await expect(filterGroup.getByRole("radio", { name: "Active" })).toBeChecked();
  for (const label of await filterGroup.locator("label").all()) {
    const box = await label.boundingBox();
    expect(box?.width ?? 0).toBeGreaterThanOrEqual(44);
    expect(box?.height ?? 0).toBeGreaterThanOrEqual(44);
  }
  await expect(page.getByTestId("fleet-alert")).toHaveCount(1);
  await expect(page.getByTestId("fleet-alert").first()).toContainText(
    "A station has stopped reporting",
  );
  await expect(page.getByTestId("fleet-alert").first()).toHaveAttribute(
    "data-alert-state",
    "active",
  );
  expect(alertRequests[0]?.searchParams.get("state")).toBe("active");

  // Switch to All: active + resolved newest first, paged 2 at a time.
  const allReq = page.waitForRequest((req) => {
    const url = new URL(req.url());
    return url.pathname === "/api/v1/alerts" && !url.searchParams.has("state");
  });
  await filterGroup.getByText("All", { exact: true }).click();
  await allReq;
  await expect(filterGroup.getByRole("radio", { name: "All" })).toBeChecked();
  await expect(page).toHaveURL(/[?&]alerts=all\b/);
  await expect(page.getByTestId("fleet-alert")).toHaveCount(2);

  // Second row is the resolved silence alert with start/end time, resolution label, and dropped count.
  const resolvedRow = page.getByTestId("fleet-alert").nth(1);
  await expect(resolvedRow).toHaveAttribute("data-alert-state", "resolved");
  await expect(resolvedRow.getByTestId("fleet-alert-state")).toHaveText("Resolved");
  await expect(resolvedRow.getByTestId("fleet-alert-resolution")).toHaveText(
    "Station reported again",
  );
  await expect(resolvedRow.getByTestId("fleet-alert-times")).toContainText("Began");
  await expect(resolvedRow.getByTestId("fleet-alert-times")).toContainText("Ended");
  await expect(resolvedRow.getByTestId("fleet-alert-times")).toContainText("3 dropped reports");

  // Load page 2 via ListFooter "Show more" button (no redundant cut note beside it).
  await expect(page.getByTestId("list-shown")).toHaveText("Shown: 2");
  await expect(page.getByTestId("fleet-alerts-cut")).toHaveCount(0);
  const page2Req = asked(page, "/alerts", { cursor: "offset:2" });
  await page.getByRole("button", { name: "Show more" }).click();
  await page2Req;
  await expect(page.getByTestId("fleet-alert")).toHaveCount(4);
  await expect(
    page.getByTestId("fleet-alert").nth(2).getByTestId("fleet-alert-resolution"),
  ).toHaveText("Microphone recording again");
  await expect(
    page.getByTestId("fleet-alert").nth(3).getByTestId("fleet-alert-resolution"),
  ).toHaveText("Microphone no longer expected to record");
  await expect(
    page.getByTestId("fleet-alert").nth(3).getByTestId("fleet-alert-times"),
  ).not.toContainText("(");

  // Load final page to reach cleared resolution.
  const page3Req = asked(page, "/alerts", { cursor: "offset:4" });
  await page.getByRole("button", { name: "Show more" }).click();
  await page3Req;
  await expect(page.getByTestId("fleet-alert")).toHaveCount(5);
  await expect(
    page.getByTestId("fleet-alert").nth(4).getByTestId("fleet-alert-resolution"),
  ).toHaveText("Condition cleared");
  await expect(page.getByTestId("list-shown")).toHaveText("All shown: 5");
  await expect(page.getByRole("button", { name: "Show more" })).toHaveCount(0);

  // Switch to Resolved: sends state=resolved and persists across reload.
  const resolvedReq = asked(page, "/alerts", { state: "resolved" });
  await filterGroup.getByText("Resolved", { exact: true }).click();
  await resolvedReq;
  await expect(filterGroup.getByRole("radio", { name: "Resolved" })).toBeChecked();
  await expect(page).toHaveURL(/[?&]alerts=resolved\b/);
  await expect(page.getByTestId("fleet-alert")).toHaveCount(2);
  await expect(page.getByTestId("fleet-alert").first()).toHaveAttribute(
    "data-alert-state",
    "resolved",
  );

  const reloadReq = asked(page, "/alerts", { state: "resolved" });
  await page.reload();
  await reloadReq;
  await expect(filterGroup.getByRole("radio", { name: "Resolved" })).toBeChecked();
  await expect(page.getByTestId("fleet-alert")).toHaveCount(2);
});

test("R1: station detail page shows resolved alert history with paging and keeps the choice in the URL", async ({
  page,
}) => {
  await mountHistoryRoutes(page, {
    alerts: [silentAlert, resolvedStalledAlert],
    pageSize: 1,
  });

  await page.goto(`/stations/${silent.id}`);
  const alertsPanel = page.getByTestId("fleet-detail-alerts");
  await expect(alertsPanel.getByRole("radio", { name: "Active" })).toBeChecked();
  await expect(alertsPanel.getByTestId("fleet-alert")).toHaveCount(1);
  await expect(alertsPanel.getByTestId("fleet-alert").first()).toContainText(
    "A station has stopped reporting",
  );

  const allReq = page.waitForRequest((req) => {
    const url = new URL(req.url());
    return (
      url.pathname === "/api/v1/alerts" &&
      url.searchParams.get("station_id") === silent.id &&
      !url.searchParams.has("state")
    );
  });
  await alertsPanel.getByText("All", { exact: true }).click();
  await allReq;
  await expect(alertsPanel.getByRole("radio", { name: "All" })).toBeChecked();
  await expect(page).toHaveURL(/[?&]alerts=all\b/);
  await expect(alertsPanel.getByTestId("fleet-alert")).toHaveCount(1);
  await expect(alertsPanel.getByTestId("list-shown")).toHaveText("Shown: 1");
  await expect(alertsPanel.getByTestId("fleet-detail-alerts-cut")).toHaveCount(0);

  const nextReq = asked(page, "/alerts", { station_id: silent.id, cursor: "offset:1" });
  await alertsPanel.getByRole("button", { name: "Show more" }).click();
  await nextReq;
  await expect(alertsPanel.getByTestId("fleet-alert")).toHaveCount(2);
  const resolvedRow = alertsPanel.getByTestId("fleet-alert").nth(1);
  await expect(resolvedRow).toContainText("A microphone is not recording");
  await expect(resolvedRow).toContainText("AudioMoth USB");
  await expect(resolvedRow.getByTestId("fleet-alert-resolution")).toHaveText(
    "Microphone recording again",
  );
  await expect(resolvedRow.getByTestId("fleet-alert-times")).toContainText("Began");
  await expect(resolvedRow.getByTestId("fleet-alert-times")).toContainText("Ended");
});

test("R2: station page shows software version and dropped reports, marking dropped reports as warning when > 0", async ({
  page,
}) => {
  await mountHistoryRoutes(page, {
    stations: [healthy, degraded],
    alerts: [resolvedClearedAlert, resolvedSilentAlert, resolvedNotExpectedAlert],
    pageSize: 10,
  });

  // Healthy station: software version visible, dropped_count = 0 with no warning tone.
  await page.goto(`/stations/${healthy.id}`);
  await expect(page.getByTestId("fleet-detail-status")).toContainText("Software");
  await expect(page.getByTestId("fleet-detail-status")).toContainText(
    healthy.report.station.software.version,
  );
  const healthyDropped = page.getByTestId("fleet-detail-dropped");
  await expect(healthyDropped).toContainText("Dropped reports");
  await expect(healthyDropped).toContainText("0");
  await expect(healthyDropped).toHaveAttribute("data-tone", "none");
  await expect(healthyDropped.locator("[data-tone]")).toHaveCount(0);

  // Degraded station with dropped_count = 3: warning dot + hint shown.
  await page.goto(`/stations/${degraded.id}`);
  await expect(page.getByTestId("fleet-detail-status")).toContainText("0.11.2");
  const troubledDropped = page.getByTestId("fleet-detail-dropped");
  await expect(troubledDropped).toContainText("Dropped reports");
  await expect(troubledDropped).toContainText("3");
  await expect(troubledDropped).toHaveAttribute("data-tone", "warning");
  await expect(troubledDropped.locator("[data-tone]")).toHaveAttribute("data-tone", "warning");
  await expect(page.getByTestId("fleet-detail-status")).toContainText(
    "Reports the station could not deliver before its last contact.",
  );
});

test("R3: stations list narrows by station state in the URL and timeline uses Stage 1 day bucket", async ({
  page,
}) => {
  await mountHistoryRoutes(page, {
    stations: [healthy, silent, degraded],
    alerts: [silentAlert, resolvedSilentAlert],
    pageSize: 10,
  });

  await page.goto("/stations");
  await expect(page.getByTestId("fleet-station")).toHaveCount(3);

  const stateSelect = page.getByTestId("filter-station-state");
  await expect(stateSelect).toBeVisible();
  await expect(stateSelect).toHaveValue("all");

  // Filter to silent stations: sends state=silent and updates URL.
  const silentReq = asked(page, "/stations", { state: "silent" });
  await stateSelect.selectOption("silent");
  await silentReq;
  await expect(page).toHaveURL(/[?&]state=silent\b/);
  await expect(page.getByTestId("fleet-station")).toHaveCount(1);
  await expect(page.getByTestId("fleet-station").first()).toContainText("Teich Süd");

  // Combining ?state=silent with ?alerts=resolved preserves both URL params across reload.
  await page.getByTestId("fleet-alerts-filter").getByText("Resolved", { exact: true }).click();
  await expect(page).toHaveURL(/[?&]state=silent\b/);
  await expect(page).toHaveURL(/[?&]alerts=resolved\b/);
  await page.reload();
  await expect(stateSelect).toHaveValue("silent");
  await expect(page.getByTestId("fleet-station")).toHaveCount(1);
  await expect(
    page.getByTestId("fleet-alerts-filter").getByRole("radio", { name: "Resolved" }),
  ).toBeChecked();
  // Even after reloading narrowed to silent stations, the resolved alert for degraded station "Wiese West" keeps its name.
  await expect(page.getByTestId("fleet-alert").first()).toContainText(degraded.name);

  // State with no matching stations shows a clear filtered empty state and a reset button.
  const errorReq = asked(page, "/stations", { state: "error" });
  await stateSelect.selectOption("error");
  await errorReq;
  await expect(page.getByTestId("fleet-stations-none-filtered")).toContainText(
    "No station is currently in this state.",
  );
  await page.getByTestId("fleet-stations-clear-filter").click();
  await expect(page).not.toHaveURL(/[?&]state=/);
  await expect(page.getByTestId("fleet-station")).toHaveCount(3);

  // Station detail timeline sends bucket=day (sole accepted Stage 1 bucket) without a redundant picker.
  const timelineReq = asked(page, `/stations/${healthy.id}/stats/detections/timeline`, {
    bucket: "day",
  });
  await page.goto(`/stations/${healthy.id}`);
  await timelineReq;
  await expect(page.getByTestId("filter-timeline-bucket")).toHaveCount(0);
  await expect(page.getByTestId("fleet-timeline-days")).toContainText("47 detections");
});

test("M1: opening /stations already narrowed by state still names every alert's station in its time zone", async ({
  page,
}) => {
  await mountHistoryRoutes(page, {
    stations: [healthy, silent],
    alerts: [silentAlert],
    pageSize: 10,
  });

  await page.goto("/stations?state=ok");
  await expect(page.getByTestId("fleet-station")).toHaveCount(1);
  await expect(page.getByTestId("fleet-station").first()).toContainText(healthy.name);
  const alertRow = page.getByTestId("fleet-alert").first();
  await expect(alertRow).toContainText(silent.name);
  // 16:00 UTC is 05:00 PM in silent's zone (Europe/Berlin), proving its zone resolved too.
  await expect(alertRow.getByTestId("fleet-alert-times")).toContainText(/05:00\sPM/);
});

test("L2: active alerts stay visible with a stale mark when a refresh fails", async ({ page }) => {
  await playBack(page, fleet, { ticking: true });
  await page.goto("/stations");
  const row = page.getByTestId("fleet-alert").first();
  await expect(row).toContainText("A station has stopped reporting");
  await expect(row.locator("[data-tone]")).toHaveAttribute("data-tone", "danger");

  const alertsUrl = (url: URL) => url.pathname === "/api/v1/alerts";
  const failAlerts = (route: { abort: () => Promise<void> }) => route.abort();
  await page.route(alertsUrl, failAlerts);
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));

  await expect(page.getByTestId("query-stale")).toContainText("The fleet server does not answer.");
  await expect(page.getByTestId("fleet-alert")).toHaveCount(1);
  await expect(row).toContainText("A station has stopped reporting");
  await expect(row.locator("[data-tone]")).toHaveAttribute("data-tone", "unknown");

  await page.unroute(alertsUrl, failAlerts);
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(page.getByTestId("query-stale")).toHaveCount(0);
  await expect(row.locator("[data-tone]")).toHaveAttribute("data-tone", "danger");
});

test("L3: active alerts panel drops its live badge once paged past the first page", async ({
  page,
}) => {
  const secondActiveAlert: FleetSchemas["FleetAlert"] = {
    ...silentAlert,
    id: "01a2479a-83a4-75c6-d102-7d8e9fa0b194",
    station_id: degraded.id,
  };
  await mountHistoryRoutes(page, {
    stations: [healthy, silent, degraded],
    alerts: [silentAlert, secondActiveAlert],
    pageSize: 1,
  });

  await page.goto("/stations");
  const alertsCard = page.locator("section, [data-slot='card']").filter({
    has: page.getByTestId("fleet-alerts-filter"),
  });
  await expect(alertsCard.locator('[data-follows="now"]')).toHaveCount(1);
  await expect(page.getByTestId("fleet-alert")).toHaveCount(1);

  const page2Req = asked(page, "/alerts", { state: "active", cursor: "offset:1" });
  await alertsCard.getByRole("button", { name: "Show more" }).click();
  await page2Req;
  await expect(page.getByTestId("fleet-alert")).toHaveCount(2);
  await expect(alertsCard.locator('[data-follows="now"]')).toHaveCount(0);
});

test("R2: resolved alert history on /stations recovers automatically on visibilitychange and stops polling once loaded", async ({
  page,
}) => {
  const { alertRequests } = await mountHistoryRoutes(page, {
    stations: [healthy, silent, degraded],
    alerts: [silentAlert, resolvedSilentAlert, resolvedStalledAlert],
    pageSize: 10,
  });

  const alertsUrl = (url: URL) => url.pathname === "/api/v1/alerts";
  let failOnce = true;
  const failFirst = async (route: {
    abort: () => Promise<void>;
    fallback: () => Promise<void>;
  }) => {
    if (failOnce) {
      failOnce = false;
      await route.abort();
      return;
    }
    await route.fallback();
  };
  await page.route(alertsUrl, failFirst);

  await page.goto("/stations?alerts=resolved");
  const alertsCard = page.locator("section, [data-slot='card']").filter({
    has: page.getByTestId("fleet-alerts-filter"),
  });
  await expect(alertsCard.getByRole("alert")).toContainText(
    "The fleet server does not answer. The page tries again by itself.",
  );

  await page.unroute(alertsUrl, failFirst);
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(page.getByTestId("fleet-alert")).toHaveCount(2);
  await expect(page.getByTestId("fleet-alert").first()).toHaveAttribute(
    "data-alert-state",
    "resolved",
  );
  const resolvedCountAfterOk = alertRequests.length;
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await page.waitForTimeout(250);
  expect(alertRequests.length).toBe(resolvedCountAfterOk);
});

test("R2: all-alerts history on a station page recovers automatically on the 30 s timer and stops polling once loaded", async ({
  page,
}) => {
  const alertsUrl = (url: URL) => url.pathname === "/api/v1/alerts";
  await playBack(page, fleet, { ticking: true });

  let stationAlertCalls = 0;
  await page.route(alertsUrl, async (route) => {
    stationAlertCalls += 1;
    if (stationAlertCalls === 1) {
      await route.abort();
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ items: [silentAlert, resolvedStalledAlert], next_cursor: null }),
    });
  });

  await page.goto(`/stations/${silent.id}?alerts=all`);
  const detailAlerts = page.getByTestId("fleet-detail-alerts");
  await expect(detailAlerts.getByRole("alert")).toContainText(
    "The fleet server does not answer. The page tries again by itself.",
  );

  await page.clock.runFor(30_000);
  await expect(detailAlerts.getByTestId("fleet-alert")).toHaveCount(2);
  expect(stationAlertCalls).toBe(2);

  // Once loaded, history stops polling so rows do not move under the reader.
  await page.clock.runFor(30_000);
  await page.waitForTimeout(200);
  expect(stationAlertCalls).toBe(2);
});

test("R4: removing a station requires typed confirmation, sends nothing on cancel, and removes it from the list on success", async ({
  page,
}) => {
  let remaining = [healthy, silent];
  const deleteRequests: { path: string; csrf: string | undefined }[] = [];

  await playBack(page, fleet);
  await page.route(
    (url) => url.pathname === "/api/v1/stations",
    async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ items: remaining, next_cursor: null }),
      });
    },
  );
  await page.route(
    (url) => url.pathname === `/api/v1/stations/${silent.id}`,
    async (route) => {
      if (route.request().method() === "DELETE") {
        deleteRequests.push({
          path: new URL(route.request().url()).pathname,
          csrf: route.request().headers()["x-silvasonic-csrf"],
        });
        remaining = remaining.filter((item) => item.id !== silent.id);
        await route.fulfill({ status: 204 });
        return;
      }
      await route.fallback();
    },
  );

  await page.goto(`/stations/${silent.id}`);
  await expect(page.getByTestId("fleet-remove-panel")).toBeVisible();
  await page.getByTestId("fleet-remove-open").click();

  const dialog = page.getByTestId("fleet-remove-dialog");
  await expect(dialog).toBeVisible();
  // Dialog names the station and states what is removed on the server vs. kept on the station.
  await expect(dialog).toContainText(silent.name);
  await expect(dialog).toContainText("stored reports, daily counts, and alert history");
  await expect(dialog).toContainText("revokes its station tokens");
  await expect(dialog).toContainText("Nothing on the station itself is changed or deleted");

  const input = dialog.getByTestId("fleet-remove-confirm-input");
  const confirmButton = dialog.getByTestId("fleet-remove-confirm");
  await expect(confirmButton).toBeDisabled();

  // Wrong name keeps confirm disabled and pressing Enter sends nothing (even asynchronously).
  await input.fill("Teich");
  await expect(confirmButton).toBeDisabled();
  await input.press("Enter");
  await page.waitForTimeout(300);
  await expect(dialog).toBeVisible();
  expect(deleteRequests).toEqual([]);

  // Cancelling closes the dialog and sends nothing.
  await dialog.getByTestId("fleet-remove-cancel").click();
  await expect(dialog).toHaveCount(0);
  expect(deleteRequests).toEqual([]);

  // Escape also cancels without sending a request.
  await page.getByTestId("fleet-remove-open").click();
  await expect(dialog).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  expect(deleteRequests).toEqual([]);

  // Typing the exact station name enables confirm and sends DELETE with CSRF header.
  await page.getByTestId("fleet-remove-open").click();
  await expect(dialog).toBeVisible();
  await dialog.getByTestId("fleet-remove-confirm-input").fill(silent.name);
  await expect(dialog.getByTestId("fleet-remove-confirm")).toBeEnabled();
  await dialog.getByTestId("fleet-remove-confirm").click();

  await expect(page).toHaveURL(/\/stations$/);
  expect(deleteRequests).toEqual([{ path: `/api/v1/stations/${silent.id}`, csrf: "1" }]);
  await expect(page.getByTestId("fleet-removed-notice")).toContainText(
    `“${silent.name}” was removed from the fleet server.`,
  );
  await expect(page.getByTestId("fleet-station")).toHaveCount(1);
  await expect(page.getByTestId("fleet-station").first()).toContainText(healthy.name);
});

test("R4: removing a station shows the server refusal reason for 403, 404, and 409", async ({
  page,
}) => {
  const refusals: Array<{
    status: number;
    code: string;
    title: string;
    detail: string;
    expected: string;
  }> = [
    {
      status: 403,
      code: "csrf_rejected",
      title: "Forbidden",
      detail: "Missing or invalid CSRF header.",
      expected: "The fleet server refused the request; reloading the page helps.",
    },
    {
      status: 403,
      code: "forbidden",
      title: "Forbidden",
      detail: "Admin role required.",
      expected: "This account may not do that on the fleet server.",
    },
    {
      status: 404,
      code: "not_found",
      title: "Not Found",
      detail: "Station was already deleted.",
      expected: "This station is no longer on the fleet server.",
    },
    {
      status: 409,
      code: "conflict",
      title: "Conflict",
      detail: "Station removal is blocked by an active task.",
      expected: "The fleet server could not remove this station in its current state.",
    },
  ];

  let nextRefusal = 0;
  await playBack(page, fleet);
  await page.route(
    (url) => url.pathname === `/api/v1/stations/${silent.id}`,
    async (route) => {
      if (route.request().method() === "DELETE") {
        const refusal = refusals[nextRefusal++];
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

  await page.goto(`/stations/${silent.id}`);

  for (const refusal of refusals) {
    await page.getByTestId("fleet-remove-open").click();
    const dialog = page.getByTestId("fleet-remove-dialog");
    await dialog.getByTestId("fleet-remove-confirm-input").fill(silent.name);
    await dialog.getByTestId("fleet-remove-confirm").click();

    await expect(page).toHaveURL(new RegExp(`/stations/${silent.id}$`));
    const alert = page.getByTestId("fleet-remove-error");
    await expect(alert).toBeVisible();
    await expect(alert).toHaveText(refusal.expected);
    await expect(alert).not.toContainText(refusal.detail);
  }
});

test("R4: remove station control respects admin access (writes_enabled and ADR-0034 roles)", async ({
  page,
}) => {
  // Read-only fleet server (writes_enabled: false): remove control is hidden.
  await playBack(page, {
    ...fleet,
    "/info": { ...fleet["/info"], writes_enabled: false },
  });
  await page.goto(`/stations/${silent.id}`);
  await expect(page.getByTestId("fleet-station-detail")).toBeVisible();
  await expect(page.getByTestId("fleet-remove-panel")).toHaveCount(0);

  // Auth active, viewer role: remove control is hidden after session resolves.
  await page.unrouteAll();
  await playBack(page, {
    ...fleet,
    "/info": { ...fleet["/info"], auth_methods: ["password"], writes_enabled: true },
    "/auth/session": sessionOf("viewer"),
  });
  const viewerSession = page.waitForResponse(
    (res) => new URL(res.url()).pathname === "/api/v1/auth/session",
  );
  await page.reload();
  await viewerSession;
  await expect(page.getByTestId("fleet-station-detail")).toBeVisible();
  await expect(page.getByTestId("fleet-remove-panel")).toHaveCount(0);

  // Auth active, operator role: remove control is still hidden (operation requires admin).
  await page.unrouteAll();
  await playBack(page, {
    ...fleet,
    "/info": { ...fleet["/info"], auth_methods: ["password"], writes_enabled: true },
    "/auth/session": sessionOf("operator"),
  });
  const operatorSession = page.waitForResponse(
    (res) => new URL(res.url()).pathname === "/api/v1/auth/session",
  );
  await page.reload();
  await operatorSession;
  await expect(page.getByTestId("fleet-station-detail")).toBeVisible();
  await expect(page.getByTestId("fleet-remove-panel")).toHaveCount(0);

  // Auth active, admin role: remove control is shown.
  await page.unrouteAll();
  await playBack(page, {
    ...fleet,
    "/info": { ...fleet["/info"], auth_methods: ["password"], writes_enabled: true },
    "/auth/session": sessionOf("admin"),
  });
  await page.reload();
  await expect(page.getByTestId("fleet-station-detail")).toBeVisible();
  await expect(page.getByTestId("fleet-remove-panel")).toBeVisible();
});

test.describe("in German", () => {
  test.use({ locale: "de-DE" });

  test("alert history, station state filter, dropped reports, and remove dialog speak German", async ({
    page,
  }) => {
    await mountHistoryRoutes(page, {
      stations: [healthy, silent, degraded],
      alerts: [silentAlert, resolvedSilentAlert],
      pageSize: 10,
    });

    await page.goto("/stations?alerts=all");
    await expect(page.getByTestId("filter-station-state")).toBeVisible();
    await expect(page.getByTestId("fleet-alerts-filter")).toContainText("Aktiv");
    await expect(page.getByTestId("fleet-alerts-filter")).toContainText("Behoben");
    const resolvedRow = page.getByTestId("fleet-alert").nth(1);
    await expect(resolvedRow.getByTestId("fleet-alert-state")).toHaveText("Behoben");
    await expect(resolvedRow.getByTestId("fleet-alert-resolution")).toHaveText(
      "Station meldet sich wieder",
    );
    await expect(resolvedRow.getByTestId("fleet-alert-times")).toContainText(
      "3 nicht zugestellte Berichte",
    );

    await page.route(
      (url) => url.pathname === `/api/v1/stations/${degraded.id}`,
      async (route) => {
        if (route.request().method() === "DELETE") {
          await route.fulfill({
            status: 404,
            contentType: "application/problem+json",
            body: JSON.stringify({
              type: "https://docs.silvasonic.de/api/problems#not_found",
              title: "Not Found",
              status: 404,
              code: "not_found",
              detail: "Station was already deleted.",
            }),
          });
          return;
        }
        await route.fallback();
      },
    );

    await page.goto(`/stations/${degraded.id}`);
    await expect(page.getByTestId("fleet-detail-dropped")).toContainText(
      "Nicht zugestellte Berichte",
    );
    await page.getByTestId("fleet-remove-open").click();
    const dialog = page.getByTestId("fleet-remove-dialog");
    await expect(dialog).toContainText("Station „Wiese West“ entfernen?");
    await expect(dialog).toContainText(
      "Auf der Station selbst wird nichts verändert oder gelöscht",
    );

    // Server refusal stays strictly German: the raw English `detail` is not shown.
    await dialog.getByTestId("fleet-remove-confirm-input").fill(degraded.name);
    await dialog.getByTestId("fleet-remove-confirm").click();
    const removeError = page.getByTestId("fleet-remove-error");
    await expect(removeError).toBeVisible();
    await expect(removeError).toHaveText("Diese Station ist nicht mehr auf dem Flottenserver.");
    await expect(removeError).not.toContainText("Station was already deleted");
    await expect(removeError).not.toContainText("Not Found");
  });
});
