// Settings › This station: name, location and time zone changed with
// PATCH /station against the version read (`If-Match`), only what changed
// sent, refusals named at their fields (lib/settings/StationPanel.svelte).
import { expect, type Page, type Request, test } from "@playwright/test";
import { playBack, recorded, type Schemas } from "./api.ts";

const STATION: Schemas["Station"] = {
  ...recorded.station,
  name: "Garten Nord",
  location: { latitude: 52.52, longitude: 13.405, elevation_m: null },
  timezone: "Europe/Berlin",
};

interface Answer {
  status?: number;
  json: unknown;
  etag?: string;
}

interface Sent {
  body: unknown;
  ifMatch: string | null;
  contentType: string | null;
}

/**
 * Serves the station: GET answers `read()`, a PATCH is recorded and answered
 * by `patch` in turn. Writes are on unless `writes` is false.
 */
async function serve(
  page: Page,
  { read, patch = [], writes = true }: { read: () => Answer; patch?: Answer[]; writes?: boolean },
): Promise<Sent[]> {
  const sent: Sent[] = [];
  await playBack(page, { "/info": { ...recorded.info, writes_enabled: writes } });
  await page.route("**/api/v1/station", async (route) => {
    const request: Request = route.request();
    let answer = read();
    if (request.method() === "PATCH") {
      sent.push({
        body: request.postDataJSON(),
        ifMatch: request.headers()["if-match"] ?? null,
        contentType: request.headers()["content-type"] ?? null,
      });
      answer = patch.shift() ?? {
        status: 500,
        json: { title: "Unexpected", status: 500, code: "internal_error" },
      };
    }
    const status = answer.status ?? 200;
    await route.fulfill({
      status,
      contentType: status < 400 ? "application/json" : "application/problem+json",
      headers: answer.etag ? { ETag: answer.etag } : {},
      body: JSON.stringify(answer.json),
    });
  });
  return sent;
}

function problem(status: number, code: string, extra: Record<string, unknown> = {}): Answer {
  return { status, json: { title: "Refused", status, code, ...extra } };
}

/** Pastes text into a field as a clipboard would. */
async function paste(page: Page, testId: string, text: string): Promise<void> {
  await page.getByTestId(testId).evaluate((element, value) => {
    const data = new DataTransfer();
    data.setData("text/plain", value);
    element.dispatchEvent(
      new ClipboardEvent("paste", { clipboardData: data, bubbles: true, cancelable: true }),
    );
  }, text);
}

test("only what changed is sent, against the version read", async ({ page }) => {
  let current: Schemas["Station"] = STATION;
  let version = '"7"';
  const sent = await serve(page, {
    read: () => ({ json: current, etag: version }),
    patch: [
      { json: { ...STATION, name: "Garten Süd", timezone: "Europe/Vienna" }, etag: '"8"' },
      {
        json: {
          ...STATION,
          name: "Garten Süd",
          timezone: "Europe/Vienna",
          location: { latitude: 48.137, longitude: 11.575, elevation_m: null },
        },
        etag: '"9"',
      },
    ],
  });
  await page.goto("/settings");
  const form = page.getByTestId("station-form");
  await expect(form.getByTestId("station-name")).toHaveValue("Garten Nord");
  await expect(form.getByTestId("station-latitude")).toHaveValue("52.52");
  await expect(form.getByTestId("station-timezone")).toHaveValue("Europe/Berlin");
  await expect(form.getByTestId("station-save")).toBeDisabled();
  // The same number in another spelling is no change.
  await form.getByTestId("station-latitude").fill("52,52");
  await expect(form.getByTestId("station-save")).toBeDisabled();
  await form.getByTestId("station-discard").click();

  await form.getByTestId("station-name").fill("  Garten Süd ");
  await form.getByTestId("station-timezone").selectOption("Europe/Vienna");
  await form.getByTestId("station-save").click();
  await expect(form.getByTestId("station-notice")).toHaveText("Saved.");
  current = { ...STATION, name: "Garten Süd", timezone: "Europe/Vienna" };
  version = '"8"';
  await expect(form.getByTestId("station-save")).toBeDisabled();
  // The shell takes the new name at once.
  await expect(page.getByText("Garten Süd").first()).toBeVisible();

  // A pair pasted into either field fills both.
  await paste(page, "station-longitude", "48.137, 11.575");
  await expect(form.getByTestId("station-latitude")).toHaveValue("48.137");
  await expect(form.getByTestId("station-longitude")).toHaveValue("11.575");
  await form.getByTestId("station-save").click();
  await expect.poll(() => sent.length).toBe(2);
  await expect(form.getByTestId("station-notice")).toHaveText("Saved.");

  expect(sent).toEqual([
    {
      body: { name: "Garten Süd", timezone: "Europe/Vienna" },
      ifMatch: '"7"',
      contentType: "application/merge-patch+json",
    },
    {
      body: { location: { latitude: 48.137, longitude: 11.575 } },
      ifMatch: '"8"',
      contentType: "application/merge-patch+json",
    },
  ]);
});

test("values the station would refuse are named at their fields, and nothing is sent", async ({
  page,
}) => {
  const sent = await serve(page, { read: () => ({ json: STATION, etag: '"7"' }) });
  await page.goto("/settings");
  const form = page.getByTestId("station-form");
  await form.getByTestId("station-name").fill("   ");
  await form.getByTestId("station-latitude").fill("91");
  await form.getByTestId("station-longitude").fill("east");
  await form.getByTestId("station-save").click();
  await expect(form.getByTestId("station-name-issue")).toHaveText("A name is needed.");
  await expect(form.getByTestId("station-latitude-issue")).toHaveText("Between −90 and 90.");
  await expect(form.getByTestId("station-longitude-issue")).toHaveText(
    "A number in decimal degrees, such as 52.52.",
  );
  await expect(form.getByTestId("station-name")).toHaveAttribute("aria-invalid", "true");
  await form.getByTestId("station-discard").click();
  await form.getByTestId("station-longitude").fill("");
  await form.getByTestId("station-save").click();
  await expect(form.getByTestId("station-location-issue")).toHaveText(
    "Both latitude and longitude, or neither.",
  );
  expect(sent).toEqual([]);
});

test("a refusal names its fields by pointer, never in the station's words", async ({ page }) => {
  const sent = await serve(page, {
    read: () => ({ json: STATION, etag: '"7"' }),
    patch: [
      problem(422, "validation_failed", {
        detail: "Zone Europe/Atlantis is not in the database",
        errors: [
          { pointer: "/timezone", code: "unknown_timezone", detail: "Europe/Atlantis is unknown" },
        ],
      }),
      problem(503, "database_busy"),
    ],
  });
  await page.goto("/settings");
  const form = page.getByTestId("station-form");
  await form.getByTestId("station-timezone").selectOption("Europe/Vienna");
  await form.getByTestId("station-save").click();
  await expect(form.getByTestId("station-timezone-issue")).toHaveText(
    "The station does not know this time zone.",
  );
  await expect(page.getByText("Atlantis")).toHaveCount(0);
  // A busy database is a moment's wait; the values stay.
  await form.getByTestId("station-save").click();
  await expect(form.getByTestId("station-notice")).toHaveText(
    "The station's database is busy; try again in a moment.",
  );
  await expect(form.getByTestId("station-timezone")).toHaveValue("Europe/Vienna");
  expect(sent).toHaveLength(2);
});

test("a station changed elsewhere keeps what was typed here", async ({ page }) => {
  let current: Schemas["Station"] = STATION;
  let version = '"7"';
  const sent = await serve(page, {
    read: () => ({ json: current, etag: version }),
    patch: [
      problem(412, "precondition_failed"),
      { json: { ...STATION, name: "Garten Ost", timezone: "Europe/Paris" }, etag: '"10"' },
    ],
  });
  await page.goto("/settings");
  const form = page.getByTestId("station-form");
  await form.getByTestId("station-timezone").selectOption("Europe/Paris");
  // Meanwhile someone else renamed the station.
  current = { ...STATION, name: "Garten Ost" };
  version = '"9"';
  await form.getByTestId("station-save").click();
  await expect(form.getByTestId("station-notice")).toContainText(
    "changed elsewhere in the meantime",
  );
  await expect(form.getByTestId("station-name")).toHaveValue("Garten Ost");
  await expect(form.getByTestId("station-timezone")).toHaveValue("Europe/Paris");
  await form.getByTestId("station-save").click();
  await expect(form.getByTestId("station-notice")).toHaveText("Saved.");
  expect(sent.map(({ body, ifMatch }) => ({ body, ifMatch }))).toEqual([
    { body: { timezone: "Europe/Paris" }, ifMatch: '"7"' },
    { body: { timezone: "Europe/Paris" }, ifMatch: '"9"' },
  ]);
});

test.describe("on a device in Berlin", () => {
  test.use({ timezoneId: "Europe/Berlin" });

  test("no time zone and no location are chosen, never taken from the device", async ({ page }) => {
    const bare = { ...STATION, location: null, timezone: null };
    const sent = await serve(page, {
      read: () => ({ json: bare, etag: '"3"' }),
      patch: [
        { json: { ...bare, name: "Garten" }, etag: '"4"' },
        { json: STATION, etag: '"5"' },
      ],
    });
    await page.goto("/settings");
    const form = page.getByTestId("station-form");
    const zone = form.getByTestId("station-timezone");
    await expect(zone).toHaveValue("");
    await expect(zone.locator("option:checked")).toHaveText("None (UTC)");
    await expect(form.getByTestId("station-latitude")).toHaveValue("");
    await form.getByTestId("station-name").fill("Garten");
    await form.getByTestId("station-save").click();
    await expect(form.getByTestId("station-notice")).toHaveText("Saved.");
    expect(sent.map(({ body }) => body)).toEqual([{ name: "Garten" }]);
  });
});

test("a station's time zone and location are removed only on request", async ({ page }) => {
  const sent = await serve(page, {
    read: () => ({ json: STATION, etag: '"7"' }),
    patch: [{ json: { ...STATION, location: null, timezone: null }, etag: '"8"' }],
  });
  await page.goto("/settings");
  const form = page.getByTestId("station-form");
  await form.getByTestId("station-latitude").fill("");
  await form.getByTestId("station-longitude").fill("");
  await form.getByTestId("station-timezone").selectOption("");
  await form.getByTestId("station-save").click();
  await expect(form.getByTestId("station-notice")).toHaveText("Saved.");
  expect(sent.map(({ body }) => body)).toEqual([{ location: null, timezone: null }]);
});

test("the fields are locked while the station takes no changes", async ({ page }) => {
  await serve(page, { read: () => ({ json: STATION, etag: '"7"' }), writes: false });
  await page.goto("/settings");
  const form = page.getByTestId("station-form");
  await expect(form.getByTestId("station-locked")).toHaveText(
    "This station accepts no changes from here.",
  );
  await expect(form.getByTestId("station-name")).toBeDisabled();
  await expect(form.getByTestId("station-timezone")).toBeDisabled();
  await expect(form.getByTestId("station-save")).toHaveCount(0);
});
