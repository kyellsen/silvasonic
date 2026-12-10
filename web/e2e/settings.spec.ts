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

test("a writable section sends only changed fields with If-Match and CSRF header", async ({
  page,
}) => {
  const sent: Array<{
    body: unknown;
    ifMatch: string | null;
    csrf: string | null;
    contentType: string | null;
  }> = [];
  const base = recorded.settings.recording ?? { auto_enrollment: true, max_microphones: 5 };
  let current = { ...base };
  let etag = '"r1"';

  await playBack(page, { "/info": { ...recorded.info, writes_enabled: true } });
  await page.route("**/api/v1/settings/recording", async (route) => {
    const req = route.request();
    if (req.method() === "PATCH") {
      sent.push({
        body: req.postDataJSON(),
        ifMatch: req.headers()["if-match"] ?? null,
        csrf: req.headers()["x-silvasonic-csrf"] ?? null,
        contentType: req.headers()["content-type"] ?? null,
      });
      current = { ...current, ...(req.postDataJSON() as Record<string, unknown>) };
      etag = '"r2"';
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: { ETag: etag },
      body: JSON.stringify(current),
    });
  });

  await page.goto("/settings");
  await expect(page.getByTestId("settings-read-only")).toHaveCount(0);
  await page.getByTestId("settings-edit-recording").click();

  const form = page.getByTestId("settings-form-recording");
  await expect(form).toBeVisible();
  await expect(form.getByTestId("settings-save-recording")).toBeDisabled();

  await form.getByTestId("settings-input-recording-max_microphones").fill("8");
  await form.getByTestId("settings-save-recording").click();

  await expect(form.getByTestId("settings-notice-recording")).toHaveText("Saved.");
  await expect(form.getByTestId("settings-save-recording")).toBeDisabled();
  expect(sent).toEqual([
    {
      body: { max_microphones: 8 },
      ifMatch: '"r1"',
      csrf: "1",
      contentType: "application/merge-patch+json",
    },
  ]);
});

test("storage thresholds ask for confirmation on 409 would_delete_recordings and surface 422 field errors", async ({
  page,
}) => {
  const base = recorded.settings.storage ?? {
    warning_percent: 70,
    critical_percent: 80,
    emergency_percent: 90,
    detection_max_age_days: null,
    cleanup_interval_s: 60,
    cleanup_batch_files: 50,
    index_interval_s: 2,
    detection_cleanup_batch_rows: 500,
    wal_checkpoint_interval_s: 300,
  };
  let calls = 0;

  await playBack(page, { "/info": { ...recorded.info, writes_enabled: true } });
  await page.route("**/api/v1/settings/storage*", async (route) => {
    const req = route.request();
    if (req.method() === "GET") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: { ETag: '"s1"' },
        body: JSON.stringify(base),
      });
      return;
    }
    calls += 1;
    const url = new URL(req.url());
    if (calls === 1) {
      await route.fulfill({
        status: 422,
        contentType: "application/problem+json",
        body: JSON.stringify({
          title: "Unprocessable Entity",
          status: 422,
          code: "validation_failed",
          errors: [{ pointer: "/warning_percent", code: "out_of_range", detail: "raw-secret" }],
        }),
      });
      return;
    }
    if (url.searchParams.get("confirm") !== "true") {
      await route.fulfill({
        status: 409,
        contentType: "application/problem+json",
        body: JSON.stringify({
          title: "Conflict",
          status: 409,
          code: "would_delete_recordings",
        }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: { ETag: '"s2"' },
      body: JSON.stringify({ ...base, warning_percent: 60 }),
    });
  });

  await page.goto("/settings");
  await page.getByTestId("settings-edit-storage").click();
  const form = page.getByTestId("settings-form-storage");
  await form.getByTestId("settings-input-storage-warning_percent").fill("60");
  await form.getByTestId("settings-save-storage").click();

  await expect(form.getByTestId("settings-issue-storage-warning_percent")).toHaveText(
    "Out of the allowed range",
  );
  await expect(page.getByText("raw-secret")).toHaveCount(0);

  // Retry triggers 409 -> confirm dialog -> confirm=true succeeds
  await form.getByTestId("settings-save-storage").click();
  const dialog = page.getByTestId("confirm");
  await expect(dialog).toBeVisible();
  await expect(dialog.getByTestId("confirm-action")).toBeEnabled();
  await dialog.getByTestId("confirm-action").click();
  await expect(form.getByTestId("settings-notice-storage")).toHaveText("Saved.");
});

test("untouched stored values outside patch bounds do not block saving another field", async ({
  page,
}) => {
  const base = {
    ...(recorded.settings.storage ?? {
      warning_percent: 70,
      critical_percent: 80,
      emergency_percent: 90,
      detection_max_age_days: null,
      cleanup_interval_s: 60,
      cleanup_batch_files: 50,
      index_interval_s: 2,
      detection_cleanup_batch_rows: 500,
      wal_checkpoint_interval_s: 300,
    }),
    warning_percent: 40,
    detection_max_age_days: 14,
  };
  let patchedBody: unknown = null;

  await playBack(page, {
    "/info": { ...recorded.info, writes_enabled: true },
    "/settings": { ...recorded.settings, storage: base },
  });
  await page.route("**/api/v1/settings/storage", async (route) => {
    const req = route.request();
    if (req.method() === "PATCH") {
      patchedBody = req.postDataJSON();
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: { ETag: '"s2"' },
        body: JSON.stringify({ ...base, ...(patchedBody as Record<string, unknown>) }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: { ETag: '"s1"' },
      body: JSON.stringify(base),
    });
  });

  await page.goto("/settings");
  await page.getByTestId("settings-edit-storage").click();
  const form = page.getByTestId("settings-form-storage");
  await form.getByTestId("settings-input-storage-emergency_percent").fill("92");
  await form.getByTestId("settings-save-storage").click();

  await expect(form.getByTestId("settings-notice-storage")).toHaveText("Saved.");
  expect(patchedBody).toEqual({ emergency_percent: 92 });
});

test("a section answering 409 settings_invalid is editable and patches with the 409 ETag", async ({
  page,
}) => {
  const { storage: _left, ...rest } = recorded.settings;
  const repaired = {
    warning_percent: 70,
    critical_percent: 80,
    emergency_percent: 90,
    detection_max_age_days: null,
    cleanup_interval_s: 60,
    cleanup_batch_files: 50,
    index_interval_s: 2,
    detection_cleanup_batch_rows: 500,
    wal_checkpoint_interval_s: 300,
  };
  const invalidProblem: Schemas["Problem"] = {
    ...INVALID_STORAGE,
    errors: [{ pointer: "/warning_percent", code: "out_of_range" }],
  };
  let patchIfMatch: string | null = null;
  let patchBody: unknown = null;

  await playBack(page, {
    "/info": { ...recorded.info, writes_enabled: true },
    "/settings": { ...rest, invalid_sections: { storage: invalidProblem } },
  });
  await page.route("**/api/v1/settings/storage", async (route) => {
    const req = route.request();
    if (req.method() === "GET") {
      await route.fulfill({
        status: 409,
        contentType: "application/problem+json",
        headers: { ETag: '"invalid-etag-1"' },
        body: JSON.stringify(invalidProblem),
      });
      return;
    }
    if (req.method() === "PATCH") {
      patchIfMatch = req.headers()["if-match"] ?? null;
      patchBody = req.postDataJSON();
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        headers: { ETag: '"repaired-etag-2"' },
        body: JSON.stringify(repaired),
      });
    }
  });

  await page.goto("/settings");
  const section = page.locator('[data-section="storage"]');
  await expect(section.getByTestId("settings-invalid")).toBeVisible();
  await expect(section.getByTestId("settings-edit-storage")).toBeVisible();

  await section.getByTestId("settings-edit-storage").click();
  const form = section.getByTestId("settings-form-storage");
  await expect(form).toBeVisible();
  await form.getByTestId("settings-input-storage-warning_percent").fill("70");
  await form.getByTestId("settings-save-storage").click();

  await expect(form.getByTestId("settings-notice-storage")).toHaveText("Saved.");
  expect(patchIfMatch).toBe('"invalid-etag-1"');
  expect(patchBody).toEqual({ warning_percent: 70 });

  await form.getByTestId("settings-close-storage").click();
  await expect(section.getByTestId("settings-invalid")).toHaveCount(0);
  await expect(section.getByText("Clean-up starts at")).toBeVisible();
});

test("repair mode lets the user revert an enum to Keep stored value or clear a non-nullable input", async ({
  page,
}) => {
  const { birdnet: _b, storage: _s, ...rest } = recorded.settings;
  const invalidBirdnet: Schemas["Problem"] = {
    type: "https://docs.silvasonic.de/api/problems#settings_invalid",
    title: "Invalid settings",
    status: 409,
    code: "settings_invalid",
    errors: [{ pointer: "/min_confidence", code: "out_of_range" }],
  };
  const invalidStorage: Schemas["Problem"] = {
    ...INVALID_STORAGE,
    errors: [{ pointer: "/warning_percent", code: "out_of_range" }],
  };
  const repairedBirdnet = {
    min_confidence: 0.7,
    sensitivity: 1,
    overlap_s: 0,
    clip_padding_s: 1,
    model: "birdnet-2.4",
    thread_count: 2,
    processing_order: "newest_first",
  };
  const repairedStorage = {
    warning_percent: 70,
    critical_percent: 80,
    emergency_percent: 90,
    detection_max_age_days: null,
    cleanup_interval_s: 60,
    cleanup_batch_files: 50,
    index_interval_s: 2,
    detection_cleanup_batch_rows: 500,
    wal_checkpoint_interval_s: 300,
  };
  let birdnetPatch: unknown = null;
  let storagePatch: unknown = null;

  await playBack(page, {
    "/info": { ...recorded.info, writes_enabled: true },
    "/settings": {
      ...rest,
      invalid_sections: { birdnet: invalidBirdnet, storage: invalidStorage },
    },
  });
  await page.route("**/api/v1/settings/birdnet", async (route) => {
    const req = route.request();
    if (req.method() === "GET") {
      await route.fulfill({
        status: 409,
        contentType: "application/problem+json",
        headers: { ETag: '"invalid-birdnet-1"' },
        body: JSON.stringify(invalidBirdnet),
      });
      return;
    }
    birdnetPatch = req.postDataJSON();
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: { ETag: '"repaired-birdnet-2"' },
      body: JSON.stringify(repairedBirdnet),
    });
  });
  await page.route("**/api/v1/settings/storage", async (route) => {
    const req = route.request();
    if (req.method() === "GET") {
      await route.fulfill({
        status: 409,
        contentType: "application/problem+json",
        headers: { ETag: '"invalid-storage-1"' },
        body: JSON.stringify(invalidStorage),
      });
      return;
    }
    storagePatch = req.postDataJSON();
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      headers: { ETag: '"repaired-storage-2"' },
      body: JSON.stringify(repairedStorage),
    });
  });

  await page.goto("/settings");

  // Enum reverted to "Keep stored value" (value="") must not fail with "Missing".
  await page.getByTestId("settings-edit-birdnet").click();
  const birdnetForm = page.getByTestId("settings-form-birdnet");
  await birdnetForm.getByTestId("settings-input-birdnet-min_confidence").fill("0.7");
  const modelSelect = birdnetForm.getByTestId("settings-input-birdnet-model");
  await modelSelect.selectOption("auto");
  await modelSelect.selectOption("");
  await birdnetForm.getByTestId("settings-save-birdnet").click();

  await expect(birdnetForm.getByTestId("settings-notice-birdnet")).toHaveText("Saved.");
  await expect(birdnetForm.getByTestId("settings-issue-birdnet-model")).toHaveCount(0);
  expect(birdnetPatch).toEqual({ min_confidence: 0.7 });

  // Non-nullable text input cleared back to empty must untouch cleanly too.
  await page.getByTestId("settings-edit-storage").click();
  const storageForm = page.getByTestId("settings-form-storage");
  await storageForm.getByTestId("settings-input-storage-warning_percent").fill("70");
  const criticalInput = storageForm.getByTestId("settings-input-storage-critical_percent");
  await criticalInput.fill("8");
  await criticalInput.fill("");
  await storageForm.getByTestId("settings-save-storage").click();

  await expect(storageForm.getByTestId("settings-notice-storage")).toHaveText("Saved.");
  await expect(storageForm.getByTestId("settings-issue-storage-critical_percent")).toHaveCount(0);
  expect(storagePatch).toEqual({ warning_percent: 70 });
});
