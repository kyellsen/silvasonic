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

const LINK: Schemas["WifiLink"] = {
  network_id: HOME.id,
  ssid: HOME.ssid,
  connected_at: "2026-12-05T08:01:00Z",
  signal_percent: 64,
  band: "5ghz",
  link_rate_bits_per_s: 144_400_000,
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
    link: LINK,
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

/** A refusal of the values that echoes the password in every place a problem may carry text. */
const ECHOING: Answer = {
  status: 422,
  json: {
    title: "Unprocessable Content",
    status: 422,
    code: "validation_failed",
    detail: `The password ${SECRET} is not a valid passphrase`,
    errors: [{ pointer: "/password", code: "invalid", input: SECRET }],
  },
};

/** The station on Wi-Fi: the network Garden carries the uplink. */
const ON_WIFI: Schemas["NetworkStatus"] = {
  ...STATUS,
  uplink: {
    type: "wifi",
    connected_at: "2026-12-05T08:01:00Z",
    ipv4_address: "192.168.178.41",
    metered: false,
  },
};

/** Records what the page writes to its console and every error it throws. */
function watch(page: Page): string[] {
  const logged: string[] = [];
  page.on("console", (message) => logged.push(message.text()));
  page.on("pageerror", (error) => logged.push(String(error)));
  return logged;
}

/**
 * Asserts that the password is nowhere the page could keep it: the address,
 * the document with its attributes, any field's value, the history's state,
 * the browser's storage, cookies and databases, the console, and the query
 * or the body of any request but the one that carried it.
 */
async function expectNowhere(page: Page, requests: Asked[], logged: string[]): Promise<void> {
  expect(page.url()).not.toContain(SECRET);
  const traces = await page.evaluate(async () => ({
    html: document.documentElement.outerHTML,
    values: [...document.querySelectorAll("input, textarea, select")].map(
      (element) => (element as HTMLInputElement).value,
    ),
    history: JSON.stringify(history.state ?? null),
    local: JSON.stringify({ ...localStorage }),
    session: JSON.stringify({ ...sessionStorage }),
    cookie: document.cookie,
    databases: JSON.stringify((await indexedDB.databases?.()) ?? []),
  }));
  expect(JSON.stringify(traces)).not.toContain(SECRET);
  expect(logged.join("\n")).not.toContain(SECRET);
  for (const request of requests) {
    expect(request.query).not.toContain(SECRET);
    if (request.method === "GET" || request.method === "DELETE") {
      expect(JSON.stringify(request.body)).not.toContain(SECRET);
    }
  }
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
  const logged = watch(page);
  let refuse = false;
  const requests = await serve(page, {
    handle: (asked) => {
      if (asked.method !== "POST") return undefined;
      return refuse
        ? ECHOING
        : { status: 201, json: { ...SHED, id: "new-1", ssid: "Neighbour", active: false } };
    },
  });
  await page.goto("/settings/network");
  await page.getByTestId("network-add").click();
  const form = page.getByTestId("network-form");
  // Over plain HTTP the form says what can be read, when it matters and when not.
  await expect(form.getByTestId("network-plain")).toContainText("unencrypted");
  const name = form.getByTestId("network-ssid");
  const field = form.getByTestId("network-password");
  // Nothing a browser or a password manager reads as a login of the station.
  await expect(name).toHaveAttribute("name", "wifi-name");
  await expect(field).toHaveAttribute("name", "wifi-key");
  await expect(field).toHaveAttribute("autocomplete", "new-password");
  for (const mark of ["data-1p-ignore", "data-lpignore", "data-bwignore", "data-form-type"]) {
    await expect(field).toHaveAttribute(mark);
  }
  await name.fill("Neighbour");
  await field.fill(SECRET);
  // Showing it changes the field's type only, and sending hides it first.
  await form.getByTestId("network-password-toggle").click();
  await expect(field).toHaveAttribute("type", "text");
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

  // A refusal that echoes the password is told in the app's words, never the station's.
  refuse = true;
  await page.getByTestId("network-add").click();
  await name.fill("Neighbour");
  await field.fill(SECRET);
  await form.getByTestId("network-password-toggle").click();
  await form.getByTestId("network-form-submit").click();
  await expect(form.getByTestId("network-form-error")).toHaveText(
    "The station did not accept the request.",
  );
  await expect(field).toHaveAttribute("type", "password");
  await expect(field).toHaveValue(SECRET);
  expect(await form.evaluate((element) => element.textContent)).not.toContain(SECRET);
  await page.keyboard.press("Escape");
  await expect(form).toHaveCount(0);
  await page.getByTestId("network-add").click();
  await expect(field).toHaveValue("");
  await form.getByRole("button", { name: "Cancel" }).click();
  await expectNowhere(page, requests, logged);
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
  await expect(confirm.getByTestId("confirm-action")).toHaveText("Remove anyway");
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

test("a new password for the network that carries the uplink is a step of its own", async ({
  page,
}) => {
  const logged = watch(page);
  let answer: Answer = ECHOING;
  const requests = await serve(page, {
    handle: (asked) => {
      if (asked.method === "GET" && asked.path === "/network") return { json: ON_WIFI };
      return asked.method === "PATCH" ? answer : undefined;
    },
  });
  await page.goto("/settings/network");
  const garden = page.locator('[data-testid="known-network"][data-ssid="Garden"]');
  await garden.getByTestId("known-change").click();
  const form = page.getByTestId("network-form");
  await expect(form.getByTestId("network-password")).toHaveValue("");
  const field = form.getByTestId("network-password");
  await field.fill(SECRET);
  // A double click on Save, or Enter twice, reaches the note, never the switch.
  await form.getByTestId("network-form-submit").dblclick();
  const note = form.getByTestId("network-switch-note");
  await expect(note).toContainText("after a short time");
  await note.getByTestId("network-switch-back").click();
  await field.press("Enter");
  await field.press("Enter");
  await expect(note).toContainText("after a short time");
  await expect(form.getByTestId("network-form-submit")).toHaveCount(0);
  // The note comes into view, on a phone too, and a click on its button right after it appeared is not taken.
  await expect(note.getByTestId("network-switch-confirm")).toBeInViewport();
  const box = await note.getByTestId("network-switch-confirm").boundingBox();
  if (box) await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
  await expect(note.getByTestId("network-switch-confirm")).toBeEnabled();
  expect(writes(requests)).toEqual([]);
  // Back leaves it unsent; asked again, the switch goes out once its button takes clicks.
  await note.getByTestId("network-switch-back").click();
  await expect(note).toHaveCount(0);
  await form.getByTestId("network-form-submit").click();
  await expect(note.getByTestId("network-switch-confirm")).toBeDisabled();
  await note.getByTestId("network-switch-confirm").click();
  // The station refused, echoing the key: the form tells the app's words and hides nothing it typed.
  await expect(form.getByTestId("network-form-error")).toHaveText(
    "The station did not accept the request.",
  );
  expect(await form.evaluate((element) => element.textContent)).not.toContain(SECRET);
  answer = {
    status: 202,
    json: {
      network_id: "home-2",
      replaces_network_id: HOME.id,
      ssid: HOME.ssid,
      outcome: "running",
      started_at: "2026-12-05T18:50:00Z",
      finished_at: null,
    },
  };
  await form.getByTestId("network-form-submit").click();
  await note.getByTestId("network-switch-confirm").click();
  await expect(form).toHaveCount(0);
  const patch = {
    method: "PATCH",
    path: "/network/wifi/networks/home-1",
    query: "",
    body: { hidden: false, password: SECRET },
  };
  expect(writes(requests)).toEqual([patch, patch]);
  await expectNowhere(page, requests, logged);
});

test("a new password while a cable carries the uplink is saved without a switch", async ({
  page,
}) => {
  const requests = await serve(page, {
    handle: (asked) => (asked.method === "PATCH" ? { json: HOME } : undefined),
  });
  await page.goto("/settings/network");
  await page
    .locator('[data-testid="known-network"][data-ssid="Garden"]')
    .getByTestId("known-change")
    .click();
  const form = page.getByTestId("network-form");
  await form.getByTestId("network-password").fill(SECRET);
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
});

test("an open network the station is on is changed without sending a password", async ({
  page,
}) => {
  const cafe = { ...HOME, ssid: "Cafe", has_password: false };
  const requests = await serve(page, {
    handle: (asked) => {
      if (asked.method === "GET" && asked.path === "/network") {
        return {
          json: {
            ...ON_WIFI,
            wifi: { ...ON_WIFI.wifi, link: { ...LINK, ssid: "Cafe" } },
          },
        };
      }
      if (asked.method === "GET" && asked.path === "/network/wifi/networks") {
        return { json: { items: [cafe, SHED], next_cursor: null } };
      }
      return asked.method === "PATCH" ? { json: { ...cafe, hidden: true } } : undefined;
    },
  });
  await page.goto("/settings/network");
  await page
    .locator('[data-testid="known-network"][data-ssid="Cafe"]')
    .getByTestId("known-change")
    .click();
  const form = page.getByTestId("network-form");
  await expect(form.getByTestId("network-open")).toBeChecked();
  await form.getByTestId("network-hidden").check();
  await form.getByTestId("network-form-submit").click();
  await expect(form).toHaveCount(0);
  expect(writes(requests)).toEqual([
    { method: "PATCH", path: "/network/wifi/networks/home-1", query: "", body: { hidden: true } },
  ]);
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

test("a double click on Remove never answers the question of cutting the uplink", async ({
  page,
}) => {
  const requests = await serve(page, {
    handle: (asked) => (asked.method === "DELETE" ? problem(409, "last_uplink") : undefined),
  });
  await page.goto("/settings/network");
  await page
    .locator('[data-testid="known-network"][data-ssid="Garden"]')
    .getByTestId("known-remove")
    .click();
  const confirm = page.getByTestId("confirm");
  await expect(confirm.getByTestId("confirm-action")).toBeEnabled();
  await confirm.getByTestId("confirm-action").dblclick();
  await expect(confirm).toContainText("Cut the station off?");
  // A second click where the button is, as soon as the question of the cut stands, is not taken.
  const action = confirm.getByTestId("confirm-action");
  const box = await action.boundingBox();
  if (box) await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
  await expect(action).toHaveText("Remove anyway");
  await expect(action).toBeEnabled();
  await confirm.getByRole("button", { name: "Cancel" }).click();
  await expect(confirm).toHaveCount(0);
  expect(writes(requests)).toEqual([
    { method: "DELETE", path: "/network/wifi/networks/home-1", query: "", body: null },
  ]);
});

test("a cancelled cut leaves the radio on, and a refused country shows the station's", async ({
  page,
}) => {
  const requests = await serve(page, {
    handle: (asked) => {
      if (asked.method !== "PATCH") return undefined;
      return "enabled" in (asked.body as object)
        ? problem(409, "last_uplink")
        : problem(409, "conflict");
    },
  });
  await page.goto("/settings/network");
  const toggle = page.getByRole("switch", { name: "Wi-Fi radio" });
  await toggle.click();
  const confirm = page.getByTestId("confirm");
  await expect(confirm).toContainText("Cut the station off?");
  await confirm.getByRole("button", { name: "Cancel" }).click();
  await expect(confirm).toHaveCount(0);
  await expect(page.getByRole("switch", { name: "Wi-Fi radio" })).toBeChecked();
  const country = page.getByTestId("network-country");
  await country.selectOption("FR");
  await expect(page.getByTestId("network-radio-notice")).toHaveText(
    "A trial is already running; its outcome follows shortly.",
  );
  await expect(page.getByTestId("network-country")).toHaveValue("DE");
  expect(writes(requests).map((request) => request.body)).toEqual([
    { enabled: false },
    { country: "FR" },
  ]);
});

test("moving among equal priorities counts the list anew, and a failed change reads it again", async ({
  page,
}) => {
  const tied = ["Alder", "Birch", "Cedar"].map((ssid, index) => ({
    ...SHED,
    id: ssid.toLowerCase(),
    ssid,
    hidden: false,
    priority: 0,
    active: index === 0,
  }));
  const requests = await serve(page, {
    handle: (asked) => {
      if (asked.method === "GET" && asked.path === "/network/wifi/networks") {
        return { json: { items: tied, next_cursor: null } };
      }
      if (asked.method !== "PATCH") return undefined;
      return asked.path.endsWith("/cedar") ? problem(422, "validation_failed") : { json: tied[0] };
    },
  });
  await page.goto("/settings/network");
  await expect(page.getByTestId("known-network")).toHaveCount(3);
  const lists = () =>
    requests.filter((r) => r.method === "GET" && r.path === "/network/wifi/networks").length;
  const before = lists();
  await page.getByRole("button", { name: "Move Cedar up" }).click();
  await expect(page.getByTestId("network-notice")).toHaveText(
    "The station did not accept the request.",
  );
  await expect.poll(lists).toBeGreaterThan(before);
  // Alder, Cedar, Birch: 2, 1, 0; Birch keeps its 0, Cedar's change is refused.
  expect(writes(requests)).toEqual([
    { method: "PATCH", path: "/network/wifi/networks/alder", query: "", body: { priority: 2 } },
    { method: "PATCH", path: "/network/wifi/networks/cedar", query: "", body: { priority: 1 } },
  ]);
});

test("an outcome the app does not know is told in words of its own", async ({ page }) => {
  await serve(page, {
    handle: (asked) =>
      asked.method === "GET" && asked.path === "/network"
        ? {
            json: {
              ...STATUS,
              last_trial: {
                network_id: SHED.id,
                ssid: SHED.ssid,
                outcome: "aborted",
                reason: "radio_lost",
                started_at: "2026-12-05T18:40:00Z",
                finished_at: "2026-12-05T18:41:00Z",
              },
            },
          }
        : undefined,
  });
  await page.goto("/settings/network");
  const trial = page.getByTestId("network-trial");
  await expect(trial).toContainText("Shed: the trial ended at");
  await expect(trial).toContainText("in a way this app does not know yet");
  await expect(trial).not.toContainText("aborted");
});

test("while a trial runs the list waits for its outcome", async ({ page }) => {
  await serve(page, {
    handle: (asked) =>
      asked.method === "GET" && asked.path === "/network"
        ? {
            json: {
              ...STATUS,
              last_trial: {
                network_id: SHED.id,
                ssid: SHED.ssid,
                outcome: "running",
                started_at: "2026-12-05T18:49:00Z",
                finished_at: null,
              },
            },
          }
        : undefined,
  });
  await page.goto("/settings/network");
  await expect(page.getByTestId("network-trial-wait")).toBeVisible();
  for (const id of ["known-up", "known-down", "known-change", "known-remove", "known-connect"]) {
    for (const button of await page.getByTestId(id).all()) await expect(button).toBeDisabled();
  }
  await expect(page.getByTestId("network-add")).toBeDisabled();
});
