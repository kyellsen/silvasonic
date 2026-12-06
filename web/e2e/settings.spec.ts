// Settings › Station: the station's settings as GET /settings sends them,
// read-only (lib/settings/fields.ts), and a section the station cannot read.
import { expect, test } from "@playwright/test";
import { playBack, recorded, type Schemas } from "./api.ts";

/** The problem document the API answers for a storage section it rejects. */
const INVALID_STORAGE: Schemas["Problem"] = {
  type: "https://docs.silvasonic.de/api/problems#settings_invalid",
  title: "Conflict",
  status: 409,
  code: "settings_invalid",
  detail: "The stored settings section storage is invalid; no service uses it as it is stored.",
  instance: "/api/v1/settings/storage",
  errors: [{ pointer: "", code: "invalid" }],
};

test("every section the station sends is shown with the app's labels", async ({ page }) => {
  await playBack(page);
  await page.goto("/settings");
  const panel = page.getByTestId("station-settings");
  await expect(panel).toBeVisible();
  const sent = Object.keys(recorded.settings).filter((name) => name !== "invalid_sections");
  for (const name of sent) {
    await expect(panel.locator(`[data-section="${name}"]`)).toBeVisible();
  }
  const storage = panel.locator('[data-section="storage"]');
  const warning = recorded.settings.storage?.warning_percent;
  if (warning === undefined) throw new Error("the recording holds no storage section");
  await expect(storage.getByText("Clean-up starts at")).toBeVisible();
  await expect(storage.getByText(`${new Intl.NumberFormat("en").format(warning)}%`)).toBeVisible();
  await expect(panel.getByTestId("settings-invalid")).toHaveCount(0);
  await expect(page.getByTestId("settings-read-only")).toBeVisible();
});

test("a section the station cannot read names its rejected fields, not its values", async ({
  page,
}) => {
  const { storage: _left, ...rest } = recorded.settings;
  await playBack(page, {
    "/settings": { ...rest, invalid_sections: { storage: INVALID_STORAGE } },
  });
  await page.goto("/settings");
  const storage = page.locator('[data-section="storage"]');
  const invalid = storage.getByTestId("settings-invalid");
  await expect(invalid).toBeVisible();
  await expect(invalid.getByText("The section as stored is invalid.")).toBeVisible();
  await expect(invalid.getByText("The section as a whole")).toBeVisible();
  await expect(invalid.getByText("Not accepted")).toBeVisible();
  await expect(storage.getByText("Clean-up starts at")).toHaveCount(0);
  await expect(page.locator('[data-section="recording"]')).toBeVisible();
});

test("the upload window is on the station's clock, and in UTC while it has no time zone", async ({
  page,
}) => {
  const settings = {
    ...recorded.settings,
    sync: { ...recorded.settings.sync, window: { start: "22:00", end: "06:00" } },
  };
  // The recorded station has no time zone: the uploader counts in UTC.
  expect(recorded.station.timezone).toBeNull();
  await playBack(page, { "/settings": settings });
  await page.goto("/settings");
  const sync = page.locator('[data-section="sync"]');
  await expect(sync.getByText("Upload window", { exact: true })).toBeVisible();
  await expect(sync.getByText("22:00\u201306:00 (UTC)")).toBeVisible();

  await page.unrouteAll({ behavior: "ignoreErrors" });
  await playBack(page, {
    "/settings": settings,
    "/station": { ...recorded.station, timezone: "Europe/Berlin" },
  });
  await page.reload();
  await expect(sync.getByText("22:00\u201306:00", { exact: true })).toBeVisible();
  await expect(sync.getByText("(UTC)")).toHaveCount(0);
});
