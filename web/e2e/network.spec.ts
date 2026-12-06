// Settings › Network (ADR-0048): the connection with the Wi-Fi signal, the
// last trial, the radio and its country, the known networks and a scan,
// against played answers of `/network`. What a person types as a password
// goes into the request's body and nowhere else.
import { expect, type Page, test } from "@playwright/test";
import { playBack, recorded, type Schemas } from "./api.ts";

const HOME: Schemas["KnownWifiNetwork"] = {
  id: "home-1",
  ssid: "Garden",
  hidden: false,
  priority: 10,
  has_password: true,
  active: true,
};
const SHED: Schemas["KnownWifiNetwork"] = {
  id: "shed-1",
  ssid: "Shed",
  hidden: true,
  priority: 5,
  has_password: true,
  active: false,
};

const STATUS: Schemas["NetworkStatus"] = {
  uplink: {
    type: "ethernet",
    connected_at: "2026-12-05T08:00:00Z",
    ipv4_address: "192.168.178.40",
    metered: false,
  },
  wifi: {
    enabled: true,
    country: "DE",
    access_point_open: false,
    link: {
      network_id: HOME.id,
      ssid: HOME.ssid,
      connected_at: "2026-12-05T08:01:00Z",
      signal_percent: 64,
      band: "5ghz",
      link_rate_bits_per_s: 144_400_000,
    },
  },
  last_trial: null,
};

const VISIBLE: Schemas["VisibleWifiNetworkPage"] = {
  items: [
    { ssid: "Garden", signal_percent: 64, band: "5ghz", security: "personal", known: true },
    { ssid: "Neighbour", signal_percent: 41, band: "2.4ghz", security: "personal", known: false },
    { ssid: "Campus", signal_percent: 30, band: "5ghz", security: "enterprise", known: false },
  ],
  next_cursor: null,
};

/** A password no page, address or store may ever hold. */
const SECRET = "correct-horse-battery";

interface Asked {
  method: string;
  path: string;
  query: string;
  body: unknown;
}

type Answer = { status?: number; json?: unknown } | undefined;

function problem(status: number, code: string): Answer {
  return { status, json: { title: "Refused", status, code } };
}

/**
 * Plays `/network` and everything under it: `handle` answers first, and what
 * it leaves goes to the defaults. Returns every request in the order made.
 */
async function serve(
  page: Page,
  {
    writes = true,
    ticking = false,
    handle = () => undefined,
  }: { writes?: boolean; ticking?: boolean; handle?: (asked: Asked) => Answer } = {},
): Promise<Asked[]> {
  await playBack(page, { "/info": { ...recorded.info, writes_enabled: writes } }, { ticking });
  const requests: Asked[] = [];
  await page.route(
    (url) => url.pathname.startsWith("/api/v1/network"),
    async (route) => {
      const request = route.request();
      const url = new URL(request.url());
      const asked: Asked = {
        method: request.method(),
        path: url.pathname.replace(/^\/api\/v1/, ""),
        query: url.search,
        body: request.postData() === null ? null : request.postDataJSON(),
      };
      requests.push(asked);
      const answer = handle(asked) ?? fallback(asked);
      if (answer?.status !== undefined && answer.status >= 400) {
        await route.fulfill({
          status: answer.status,
          contentType: "application/problem+json",
          body: JSON.stringify(answer.json),
        });
      } else if (answer?.status === 204) {
        await route.fulfill({ status: 204 });
      } else {
        await route.fulfill({ status: answer?.status ?? 200, json: answer?.json ?? {} });
      }
    },
  );
  return requests;
}

function fallback(asked: Asked): Answer {
  if (asked.method !== "GET") return { json: {} };
  if (asked.path === "/network") return { json: STATUS };
  if (asked.path === "/network/wifi/networks")
    return { json: { items: [HOME, SHED], next_cursor: null } };
  if (asked.path === "/network/wifi/scan") return { json: VISIBLE };
  return problem(404, "not_found");
}

function writes(requests: Asked[]): Asked[] {
  return requests.filter((request) => request.method !== "GET");
}

test("the page shows how the station is connected, with the Wi-Fi signal while the cable carries it", async ({
  page,
}) => {
  await serve(page, { writes: false });
  await page.goto("/settings");
  await page.getByTestId("settings-network").click();
  await expect(page).toHaveURL(/\/settings\/network$/);
  const connection = page.getByTestId("network-connection");
  await expect(connection).toContainText("Ethernet");
  await expect(connection).toContainText("192.168.178.40");
  const link = page.getByTestId("network-link");
  await expect(link).toContainText("Garden");
  await expect(link).toContainText("64%");
  await expect(link).toContainText("5 GHz");
  await expect(link).toContainText("144 Mbit/s");
  await expect(page.getByTestId("network-trial")).toContainText("No network has been tried");
  // Read only: a sentence says why, and nothing offers a change.
  await expect(page.getByTestId("network-read-only")).toBeVisible();
  await expect(page.getByTestId("network-radio-switch")).toHaveCount(0);
  await expect(page.getByTestId("network-add")).toHaveCount(0);
  await expect(page.getByTestId("known-connect")).toHaveCount(0);
  await expect(page.getByTestId("network-radio")).toContainText("Germany");
  const known = page.getByTestId("known-network");
  await expect(known).toHaveCount(2);
  await expect(known.first()).toContainText("Garden");
  await expect(known.first().getByTestId("known-active")).toBeVisible();
  await expect(known.nth(1)).toContainText("Hidden");
});

test("a station without the network helper says the page is not there yet", async ({ page }) => {
  await serve(page, { handle: () => problem(503, "network_unavailable") });
  await page.goto("/settings/network");
  await expect(page.getByTestId("network-absent")).toContainText(
    "Not available on this station yet",
  );
  await expect(page.getByTestId("network-connection")).toHaveCount(0);
  await expect(page.locator('main [role="alert"]')).toHaveCount(0);
});

test("a password goes into the request's body and nowhere else", async ({ page }) => {
  let refuse = false;
  const requests = await serve(page, {
    handle: (asked) => {
      if (asked.method !== "POST") return undefined;
      return refuse
        ? problem(422, "validation_failed")
        : { status: 201, json: { ...SHED, id: "new-1", ssid: "Neighbour", active: false } };
    },
  });
  await page.goto("/settings/network");
  await page.getByTestId("network-add").click();
  const form = page.getByTestId("network-form");
  // Over plain HTTP the form says what can be read, when it matters and when not.
  await expect(form.getByTestId("network-plain")).toContainText("unencrypted");
  await form.getByTestId("network-ssid").fill("Neighbour");
  const field = form.getByTestId("network-password");
  await expect(field).toHaveAttribute("autocomplete", "new-password");
  await field.fill(SECRET);
  // Showing it changes the field's type only.
  await form.getByTestId("network-password-toggle").click();
  await expect(field).toHaveAttribute("type", "text");
  await form.getByTestId("network-password-toggle").click();
  await expect(field).toHaveAttribute("type", "password");
  await form.getByTestId("network-form-submit").click();
  await expect(form).toHaveCount(0);
  expect(writes(requests)).toEqual([
    {
      method: "POST",
      path: "/network/wifi/networks",
      query: "",
      body: { ssid: "Neighbour", password: SECRET, hidden: false, priority: 4 },
    },
  ]);

  // A refusal says so in words of its own, and the field is empty when the form opens again.
  refuse = true;
  await page.getByTestId("network-add").click();
  await form.getByTestId("network-ssid").fill("Neighbour");
  await form.getByTestId("network-password").fill(SECRET);
  await form.getByTestId("network-form-submit").click();
  await expect(form.getByTestId("network-form-error")).toHaveText(
    "The station did not accept the request.",
  );
  await form.getByRole("button", { name: "Cancel" }).click();
  await expect(form).toHaveCount(0);
  await page.getByTestId("network-add").click();
  await expect(form.getByTestId("network-password")).toHaveValue("");
  await form.getByRole("button", { name: "Cancel" }).click();

  expect(page.url()).not.toContain(SECRET);
  await expect(page.locator("body")).not.toContainText(SECRET);
  const stored = await page.evaluate(() =>
    JSON.stringify({ local: { ...localStorage }, session: { ...sessionStorage } }),
  );
  expect(stored).not.toContain(SECRET);
  for (const request of requests) expect(request.query).not.toContain(SECRET);
});

test("adding while a trial runs is a calm notice, and the form stays as typed", async ({
  page,
}) => {
  await serve(page, {
    handle: (asked) => (asked.method === "POST" ? problem(409, "conflict") : undefined),
  });
  await page.goto("/settings/network");
  await page.getByTestId("network-add").click();
  const form = page.getByTestId("network-form");
  await form.getByTestId("network-ssid").fill("Neighbour");
  await form.getByTestId("network-password").fill(SECRET);
  await form.getByTestId("network-form-submit").click();
  await expect(form.getByTestId("network-form-notice")).toHaveText(
    "A trial is already running; its outcome follows shortly.",
  );
  await expect(form.getByTestId("network-form-error")).toHaveCount(0);
  await expect(page.locator('[role="alert"]')).toHaveCount(0);
  await expect(form.getByTestId("network-ssid")).toHaveValue("Neighbour");
});

test("connecting asks first, then the page follows the trial to its outcome", async ({ page }) => {
  let trial: Schemas["WifiTrial"] | null = null;
  const requests = await serve(page, {
    handle: (asked) => {
      if (asked.method === "POST" && asked.path.endsWith("/connect")) {
        trial = {
          network_id: SHED.id,
          ssid: SHED.ssid,
          outcome: "running",
          started_at: "2026-12-05T18:50:00Z",
          finished_at: null,
        };
        return { status: 202, json: trial };
      }
      if (asked.method === "GET" && asked.path === "/network") {
        return { json: { ...STATUS, last_trial: trial } };
      }
      return undefined;
    },
    ticking: true,
  });
  await page.goto("/settings/network");
  const shed = page.locator('[data-testid="known-network"][data-ssid="Shed"]');
  await shed.getByTestId("known-connect").click();
  const confirm = page.getByTestId("confirm");
  await expect(confirm).toContainText(
    "goes back to its previous connection by itself after a short time",
  );
  await expect(confirm).toContainText("Last trial");
  expect(writes(requests)).toEqual([]);
  await confirm.getByTestId("confirm-action").click();
  await expect(page.getByTestId("network-trial")).toContainText("Trying Shed since");
  expect(writes(requests)).toEqual([
    { method: "POST", path: "/network/wifi/networks/shed-1/connect", query: "", body: null },
  ]);
  trial = {
    network_id: SHED.id,
    ssid: SHED.ssid,
    outcome: "rolled_back",
    reason: "wrong_password",
    started_at: "2026-12-05T18:50:00Z",
    finished_at: "2026-12-05T18:51:30Z",
  };
  await page.clock.runFor(3_000);
  await expect(page.getByTestId("network-trial")).toContainText(
    "Shed did not come up; the station went back to its previous connection",
  );
  await expect(page.getByTestId("network-trial")).toContainText("The password was wrong.");
});

test("switching Wi-Fi off with no other connection asks, and only then goes ahead", async ({
  page,
}) => {
  let off = false;
  const requests = await serve(page, {
    handle: (asked) => {
      if (asked.method === "PATCH" && asked.path === "/network/wifi") {
        if (!asked.query.includes("confirm=true")) return problem(409, "last_uplink");
        off = true;
        return { json: { ...STATUS.wifi, enabled: false, link: null } };
      }
      if (asked.method === "GET" && asked.path === "/network" && off) {
        return {
          json: { ...STATUS, uplink: null, wifi: { ...STATUS.wifi, enabled: false, link: null } },
        };
      }
      return undefined;
    },
  });
  await page.goto("/settings/network");
  const toggle = page.getByRole("switch", { name: "Wi-Fi radio" });
  await expect(toggle).toBeChecked();
  await toggle.click();
  const confirm = page.getByTestId("confirm");
  await expect(confirm).toContainText("Cut the station off?");
  await expect(confirm).toContainText("keeps recording");
  await confirm.getByTestId("confirm-action").click();
  await expect(toggle).not.toBeChecked();
  await expect(page.getByTestId("network-link")).toContainText("Wi-Fi is switched off.");
  expect(writes(requests)).toEqual([
    { method: "PATCH", path: "/network/wifi", query: "", body: { enabled: false } },
    { method: "PATCH", path: "/network/wifi", query: "?confirm=true", body: { enabled: false } },
  ]);
});

test("a station that stopped taking changes says so beside the radio", async ({ page }) => {
  await serve(page, {
    handle: (asked) => (asked.method === "PATCH" ? problem(403, "writes_disabled") : undefined),
  });
  await page.goto("/settings/network");
  await page.getByRole("switch", { name: "Wi-Fi radio" }).click();
  await expect(page.getByTestId("network-radio-notice")).toHaveText(
    "This station accepts no changes from here.",
  );
  await expect(page.locator('main [role="alert"]')).toHaveCount(0);
});

test("removing a network asks, and its last uplink asks again", async ({ page }) => {
  const requests = await serve(page, {
    handle: (asked) => {
      if (asked.method !== "DELETE") return undefined;
      return asked.query.includes("confirm=true") ? { status: 204 } : problem(409, "last_uplink");
    },
  });
  await page.goto("/settings/network");
  const garden = page.locator('[data-testid="known-network"][data-ssid="Garden"]');
  await garden.getByTestId("known-remove").click();
  const confirm = page.getByTestId("confirm");
  await expect(confirm).toContainText("Remove Garden?");
  await confirm.getByTestId("confirm-action").click();
  await expect(confirm).toContainText("Garden is the station's only connection");
  await confirm.getByTestId("confirm-action").click();
  await expect(confirm).toHaveCount(0);
  expect(writes(requests)).toEqual([
    { method: "DELETE", path: "/network/wifi/networks/home-1", query: "", body: null },
    { method: "DELETE", path: "/network/wifi/networks/home-1", query: "?confirm=true", body: null },
  ]);
});

test("moving a network swaps two priorities and reads the list again", async ({ page }) => {
  const requests = await serve(page, {
    handle: (asked) =>
      asked.method === "PATCH"
        ? { json: { ...HOME, priority: (asked.body as { priority: number }).priority } }
        : undefined,
  });
  await page.goto("/settings/network");
  await expect(page.getByTestId("known-network")).toHaveCount(2);
  const lists = () =>
    requests.filter((r) => r.method === "GET" && r.path === "/network/wifi/networks").length;
  const before = lists();
  await page.getByRole("button", { name: "Move Garden down" }).click();
  await expect.poll(lists).toBeGreaterThan(before);
  expect(writes(requests)).toEqual([
    { method: "PATCH", path: "/network/wifi/networks/home-1", query: "", body: { priority: 5 } },
    { method: "PATCH", path: "/network/wifi/networks/shed-1", query: "", body: { priority: 10 } },
  ]);
});

test("the country is proposed from the station's time zone and set only on request", async ({
  page,
}) => {
  const requests = await serve(page, {
    handle: (asked) => {
      if (asked.method === "GET" && asked.path === "/network") {
        return { json: { ...STATUS, wifi: { ...STATUS.wifi, country: "FR" } } };
      }
      if (asked.method === "PATCH") return { json: { ...STATUS.wifi, country: "DE" } };
      return undefined;
    },
  });
  await page.route("**/api/v1/station", (route) =>
    route.fulfill({ json: { ...recorded.station, timezone: "Europe/Berlin" } }),
  );
  await page.goto("/settings/network");
  const proposal = page.getByTestId("network-country-proposal");
  await expect(proposal).toContainText("The station's time zone Europe/Berlin lies in Germany.");
  await expect(page.getByTestId("network-country")).toHaveValue("FR");
  expect(writes(requests)).toEqual([]);
  await proposal.getByRole("button", { name: "Set Germany" }).click();
  await expect
    .poll(() => writes(requests))
    .toEqual([{ method: "PATCH", path: "/network/wifi", query: "", body: { country: "DE" } }]);
});

test("a new password for the network the station is in asks before it switches", async ({
  page,
}) => {
  const requests = await serve(page, {
    handle: (asked) =>
      asked.method === "PATCH"
        ? {
            status: 202,
            json: {
              network_id: "home-2",
              replaces_network_id: HOME.id,
              ssid: HOME.ssid,
              outcome: "running",
              started_at: "2026-12-05T18:50:00Z",
              finished_at: null,
            },
          }
        : undefined,
  });
  await page.goto("/settings/network");
  const garden = page.locator('[data-testid="known-network"][data-ssid="Garden"]');
  await garden.getByTestId("known-change").click();
  const form = page.getByTestId("network-form");
  await expect(form.getByTestId("network-password")).toHaveValue("");
  await form.getByTestId("network-password").fill(SECRET);
  await form.getByTestId("network-form-submit").click();
  await expect(form.getByTestId("network-switch-note")).toContainText("after a short time");
  expect(writes(requests)).toEqual([]);
  await form.getByTestId("network-form-submit").click();
  await expect(form).toHaveCount(0);
  expect(writes(requests)).toEqual([
    {
      method: "PATCH",
      path: "/network/wifi/networks/home-1",
      query: "",
      body: { hidden: false, password: SECRET },
    },
  ]);
  await expect(page.locator("body")).not.toContainText(SECRET);
});

test("a scan runs only on request and offers only networks the station can join", async ({
  page,
}) => {
  const requests = await serve(page);
  await page.goto("/settings/network");
  await expect(page.getByTestId("known-network")).toHaveCount(2);
  expect(requests.some((r) => r.path === "/network/wifi/scan")).toBe(false);
  await page.getByTestId("network-scan").click();
  const visible = page.getByTestId("visible-network");
  await expect(visible).toHaveCount(3);
  await expect(visible.nth(0)).toContainText("Known");
  await expect(visible.nth(2).getByTestId("visible-unsupported")).toHaveText("Not supported");
  await expect(visible.nth(2).getByTestId("visible-add")).toHaveCount(0);
  await visible.nth(1).getByTestId("visible-add").click();
  await expect(page.getByTestId("network-ssid")).toHaveValue("Neighbour");
});
