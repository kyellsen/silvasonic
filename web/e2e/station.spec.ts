// The Station pages: identity, microphones, storage with its forecast, from
// the recorded answers of a real station.
import { expect, test } from "@playwright/test";
import { onPhone, playBack, recorded } from "./api.ts";
import { reported } from "./reported.ts";

test("names the station and lists its microphones", async ({ page }) => {
  await playBack(page);
  await page.goto("/station");
  const line = page.getByTestId("station-identity-line");
  await expect(line).toContainText(recorded.station.name);
  await expect(line).toContainText(recorded.station.software.version);
  const cards = page.getByTestId("microphone-card");
  await expect(cards).toHaveCount(recorded.microphones.items.length);
  for (const [index, microphone] of recorded.microphones.items.entries()) {
    await expect(cards.nth(index)).toContainText(microphone.name);
    // The API knows no live state yet and says so; the card does not guess.
    await expect(cards.nth(index)).toContainText("State unknown");
  }
});

test("a microphone that reports its state shows it", async ({ page }) => {
  await playBack(page, reported);
  await page.goto("/station");
  const cards = page.getByTestId("microphone-card");
  await expect(cards.nth(0)).toContainText("Recording");
  await expect(cards.nth(1)).toContainText("Recording failed");
});

test("a microphone opens in the details", async ({ page }, testInfo) => {
  await playBack(page);
  await page.goto("/station");
  await page.getByTestId("microphone-card").first().click();
  const shown = page
    .getByTestId(onPhone(testInfo.project.name) ? "inspector-sheet" : "inspector")
    .getByTestId("microphone-details");
  await expect(shown).toBeVisible();
  await expect(shown).toContainText(recorded.microphones.items[0]?.name ?? "");
});

test("storage shows usage, thresholds and the forecast", async ({ page }) => {
  await playBack(page);
  await page.goto("/station");
  await page.getByRole("link", { name: "Storage and Sync" }).click();
  await expect(page).toHaveURL(/\/station\/storage$/);
  const storage = recorded.storage;
  const percent = new Intl.NumberFormat("en", { style: "percent" });
  await expect(page.getByTestId("storage-usage")).toContainText(
    percent.format(storage.used_percent / 100),
  );
  await expect(page.getByTestId("storage-usage")).toContainText(
    percent.format(storage.thresholds.warning_percent / 100),
  );
  const days = new Intl.NumberFormat("en").format(Math.round(storage.days_until_cleanup ?? 0));
  await expect(page.getByTestId("storage-forecast")).toContainText(`${days} days`);
  // The upload state is not served yet.
  await expect(page.locator('main [data-state="unavailable"]')).toContainText(
    "Upload state is not reported yet",
  );
});

test("diagnostics hold the identity of the station", async ({ page }) => {
  await playBack(page);
  await page.goto("/station/diagnostics");
  const identity = page.getByTestId("station-identity");
  await expect(identity).toContainText(recorded.station.id);
  await expect(identity).toContainText(recorded.station.timezone ?? "Not set");
  await expect(identity).toContainText(recorded.station.hardware?.architecture ?? "");
});
