// The shell (docs/arch/web_interface_shell.md): the wide shell and the phone
// shell around the same pages, the time range in the address, theme,
// language and the command palette.
import { expect, test } from "@playwright/test";
import { onPhone, playBack, recorded } from "./api.ts";

test.beforeEach(async ({ page }) => {
  await playBack(page);
});

test("the shell fits the screen: header, menu and inspector, or head and tab bar", async ({
  page,
}, testInfo) => {
  await page.goto("/");
  if (onPhone(testInfo.project.name)) {
    await expect(page.getByTestId("phone-head")).toBeVisible();
    await expect(page.getByTestId("tab-bar")).toBeVisible();
    await expect(page.getByTestId("menu")).toHaveCount(0);
    await expect(page.getByTestId("header")).toHaveCount(0);
    return;
  }
  await expect(page.getByTestId("header")).toBeVisible();
  await expect(page.getByTestId("menu")).toHaveAttribute("data-state", "open");
  await expect(page.getByTestId("inspector")).toHaveAttribute("data-mode", "column");
  await expect(page.getByTestId("tab-bar")).toHaveCount(0);
});

test("the menu collapses to a rail and stays so after a reload", async ({ page }, testInfo) => {
  test.skip(onPhone(testInfo.project.name), "the phone shell has a tab bar, no menu");
  await page.goto("/");
  await page.getByRole("button", { name: "Collapse menu" }).click();
  await expect(page.getByTestId("menu")).toHaveAttribute("data-state", "rail");
  await page.reload();
  await expect(page.getByTestId("menu")).toHaveAttribute("data-state", "rail");
});

test("the inspector below 1280 px is a drawer over the page", async ({ page }, testInfo) => {
  test.skip(onPhone(testInfo.project.name), "the phone shell shows details in a sheet");
  await page.setViewportSize({ width: 1100, height: 800 });
  await page.goto("/");
  await expect(page.getByTestId("inspector")).toHaveCount(0);
  await page.getByRole("button", { name: "Show details" }).click();
  await expect(page.getByTestId("inspector")).toHaveAttribute("data-mode", "drawer");
});

test("the time range is in the address and travels with the links", async ({ page }, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  await page.goto("/");
  if (phone) {
    await page.getByTestId("range-chip").click();
    await expect(page.getByTestId("range-sheet")).toBeVisible();
    await page.getByTestId("range-sheet").getByRole("radio", { name: "7 days" }).click();
  } else {
    await page.getByTestId("range-control").getByRole("radio", { name: "7 days" }).click();
  }
  await expect(page).toHaveURL(/[?&]range=7d\b/);

  await page.reload();
  await expect(page).toHaveURL(/[?&]range=7d\b/);
  if (phone) {
    await expect(page.getByTestId("range-chip")).toContainText("7 days");
  } else {
    await expect(
      page.getByTestId("range-control").getByRole("radio", { name: "7 days" }),
    ).toHaveAttribute("aria-checked", "true");
  }

  // The range goes along to a page without a time axis and comes back.
  const nav = phone ? page.getByTestId("tab-bar") : page.getByTestId("menu");
  await nav.getByRole("link", { name: "Station" }).click();
  await expect(page).toHaveURL(/\/station\?range=7d$/);
  await nav.getByRole("link", { name: phone ? "Today" : "Overview" }).click();
  await expect(page).toHaveURL(/\/\?range=7d$/);
});

test("a page without a time axis says Now instead of a range", async ({ page }, testInfo) => {
  await page.goto("/station");
  await expect(page.getByTestId("range-now")).toHaveText("Now");
  await expect(
    page.getByTestId(onPhone(testInfo.project.name) ? "range-chip" : "range-control"),
  ).toHaveCount(0);
});

test("the theme toggle sets the other scheme and returns to the device's", async ({
  page,
}, testInfo) => {
  test.skip(onPhone(testInfo.project.name), "on the phone the theme is set under Settings");
  await page.goto("/");
  const html = page.locator("html");
  await expect(html).not.toHaveAttribute("data-theme", /.+/);
  await page.getByTestId("theme-toggle").click();
  await expect(html).toHaveAttribute("data-theme", "dark");
  await page.reload();
  await expect(html).toHaveAttribute("data-theme", "dark");
  // Back to light, which is what the device asks for: the choice is automatic again.
  await page.getByTestId("theme-toggle").click();
  await expect(html).not.toHaveAttribute("data-theme", /.+/);
});

test("the language menu relabels the shell and asks the API in that language", async ({
  page,
}, testInfo) => {
  test.skip(onPhone(testInfo.project.name), "on the phone the language is set under Settings");
  await page.goto("/");
  await page.getByRole("button", { name: "Language: English" }).click();
  // The browser of the tests asks for English; the header follows the app's
  // language, and every list with species names is read again in it.
  const asked = ["/api/v1/species", "/api/v1/detections"].map((path) =>
    page.waitForRequest(
      (request) =>
        new URL(request.url()).pathname === path &&
        (request.headers()["accept-language"] ?? "").startsWith("de"),
    ),
  );
  await page.getByRole("menuitemradio", { name: "Deutsch" }).click();
  await expect(page.getByTestId("menu").getByRole("link", { name: "Überblick" })).toBeVisible();
  await expect(page.locator("html")).toHaveAttribute("lang", "de");
  await Promise.all(asked);
});

test("the phone sets language and theme under Settings", async ({ page }, testInfo) => {
  test.skip(!onPhone(testInfo.project.name), "the wide shell has both in the header");
  await page.goto("/settings");
  // The options are labels around their radio buttons; a finger taps the label.
  await page.getByText("Deutsch", { exact: true }).click();
  await expect(page.getByRole("radio", { name: "Deutsch" })).toBeChecked();
  await expect(page.getByTestId("tab-bar").getByRole("link", { name: "Heute" })).toBeVisible();
  await page.getByText("Dunkel", { exact: true }).click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
});

test("the command palette opens by key and goes to a page", async ({ page }, testInfo) => {
  await page.goto("/");
  if (onPhone(testInfo.project.name)) {
    await page.getByTestId("phone-head").getByRole("button", { name: "Search" }).click();
  } else {
    // The key is the shell's: wait until it is there to take it.
    await expect(page.getByTestId("header")).toBeVisible();
    await page.keyboard.press("Control+k");
  }
  const palette = page.getByTestId("command-palette");
  await expect(palette).toBeVisible();
  await palette.getByRole("combobox").fill("Station");
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/station$/);
  await expect(palette).toHaveCount(0);
});

test("a page that is not built yet says so", async ({ page }) => {
  await page.goto("/live");
  await expect(page.getByTestId("coming-page")).toBeVisible();
});

test("there is no bell while the station reports no alerts, and one once it does", async ({
  page,
}) => {
  await page.goto("/");
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  await expect(page.getByRole("button", { name: /^Notifications/ })).toHaveCount(0);

  await page.unrouteAll();
  await playBack(page, { "/alerts": { items: [], next_cursor: null } });
  await page.reload();
  await page.getByRole("button", { name: "Notifications" }).click();
  await expect(page.getByText("No open alerts.")).toBeVisible();
});

test("an alert is worded by the app and leads to the page of its cause", async ({ page }) => {
  const microphone = recorded.microphones.items[0];
  const alert = {
    severity: "warning",
    state: "active",
    subject: null,
    params: {},
    raised_at: "2026-12-05T17:32:24Z",
  };
  await playBack(page, {
    "/alerts": {
      items: [
        {
          ...alert,
          id: "270c9a53-e930-52cb-b2eb-994272c73bf8",
          code: "recording.stalled",
          severity: "critical",
          subject: { type: "microphone", id: microphone?.id },
        },
        { ...alert, id: "270c9a53-e930-52cb-b2eb-994272c73bf9", code: "update.available" },
      ],
      next_cursor: null,
    },
  });
  await page.goto("/");
  await page.getByRole("button", { name: "Notifications: 2 open" }).click();
  const alerts = page.getByTestId("alerts");
  await expect(alerts.getByRole("listitem").first()).toContainText("A microphone is not recording");
  await expect(alerts.getByRole("listitem").first()).toContainText(microphone?.name ?? "");
  // A code the app has no words for is shown as it came.
  await expect(alerts.getByRole("listitem").nth(1)).toContainText("update.available");
  await alerts.getByRole("link").click();
  await expect(page).toHaveURL(/\/station$/);
  await expect(alerts).toHaveCount(0);
});

test("the app starts and changes page without an error in the page", async ({ page }, testInfo) => {
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.goto("/");
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  const nav = page.getByTestId(onPhone(testInfo.project.name) ? "tab-bar" : "menu");
  await nav.getByRole("link", { name: "Station" }).click();
  await expect(page.getByTestId("microphone-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("live appears in navigation only when the station advertises live_audio", async ({
  page,
}, testInfo) => {
  const phone = onPhone(testInfo.project.name);
  const nav = page.getByTestId(phone ? "tab-bar" : "menu");

  // Default recorded station lacks `live_audio`: no Live link in navigation.
  await page.goto("/");
  await expect(nav).toBeVisible();
  await expect(nav.getByRole("link", { name: "Live" })).toHaveCount(0);

  // Station advertising `live_audio`: Live appears in menu / tab bar.
  await page.unrouteAll();
  await playBack(page, {
    "/info": { ...recorded.info, capabilities: [...recorded.info.capabilities, "live_audio"] },
  });
  await page.reload();
  await expect(nav.getByRole("link", { name: "Live" })).toBeVisible();
});

test("header notifications can be narrowed by min_severity", async ({ page }) => {
  const microphone = recorded.microphones.items[0];
  const base = {
    state: "active",
    subject: null,
    params: {},
    raised_at: "2026-12-05T17:32:24Z",
  };
  await page.unrouteAll();
  await playBack(page, {
    "/alerts": {
      items: [
        {
          ...base,
          id: "270c9a53-e930-52cb-b2eb-994272c73bf8",
          code: "recording.stalled",
          severity: "critical",
          subject: { type: "microphone", id: microphone?.id },
        },
        {
          ...base,
          id: "270c9a53-e930-52cb-b2eb-994272c73bf9",
          code: "storage.warning",
          severity: "warning",
          params: { used_percent: 72 },
        },
        {
          ...base,
          id: "270c9a53-e930-52cb-b2eb-994272c73bfa",
          code: "update.available",
          severity: "info",
        },
      ],
      next_cursor: null,
    },
  });
  await page.goto("/");
  await page.getByRole("button", { name: "Notifications: 3 open" }).click();
  const list = page.getByTestId("alerts");
  await expect(list.getByRole("listitem")).toHaveCount(3);

  const severity = page.getByTestId("notifications-severity");
  await expect(severity.getByRole("radio", { name: "All" })).toBeChecked();

  const criticalReq = page.waitForRequest((request) => {
    const url = new URL(request.url());
    return url.pathname === "/api/v1/alerts" && url.searchParams.get("min_severity") === "critical";
  });
  await severity.getByText("Critical", { exact: true }).click();
  await criticalReq;
  await expect(severity.getByRole("radio", { name: "Critical" })).toBeChecked();
  await expect(list.getByRole("listitem")).toHaveCount(1);
  await expect(list.getByRole("listitem").first()).toContainText("A microphone is not recording");
  // The bell badge still reports all 3 open alerts.
  await expect(page.getByTestId("notifications-badge")).toHaveText("3");

  const warningReq = page.waitForRequest((request) => {
    const url = new URL(request.url());
    return url.pathname === "/api/v1/alerts" && url.searchParams.get("min_severity") === "warning";
  });
  await severity.getByText("Warning+", { exact: true }).click();
  await warningReq;
  await expect(severity.getByRole("radio", { name: "Warning+" })).toBeChecked();
  await expect(list.getByRole("listitem")).toHaveCount(2);

  await severity.getByText("All", { exact: true }).click();
  await expect(severity.getByRole("radio", { name: "All" })).toBeChecked();
  await expect(list.getByRole("listitem")).toHaveCount(3);
  await expect(page.getByTestId("notifications-badge")).toHaveText("3");
});
