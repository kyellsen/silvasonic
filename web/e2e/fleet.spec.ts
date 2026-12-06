// The Console in front of a fleet server (ADR-0047 §2.7, console draft §4):
// the everyday view of the stations, the one most in need first, with the
// alerts open across all of them; and the addresses of the other app, which
// lead to the home of the one the server serves.
import { expect, test } from "@playwright/test";
import { playBack, recorded } from "./api.ts";
import { fleet, healthy } from "./fleet.ts";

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
  // Told in the station's zone: 15:50 UTC is 16:50 in Berlin.
  await expect(silent.getByTestId("fleet-station-silent")).toHaveText(
    /^No contact since Dec 5, 04:50\sPM$/,
  );
  await expect(silent.getByTestId("fleet-station-alerts")).toHaveText("Critical: 1");
  await expect(silent.getByTestId("fleet-station-microphones")).toContainText("AudioMoth USB");
  await expect(silent).toContainText("As of its last report");

  const ok = cards.last();
  await expect(ok).toHaveAttribute("data-state", "ok");
  await expect(ok.getByRole("heading")).toHaveText(healthy.name);
  await expect(ok).toContainText("In order · Last contact: 40 sec. ago");
  await expect(ok.getByTestId("fleet-station-recording")).toHaveText("2 of 2 microphones");
  const microphones = ok.getByTestId("fleet-station-microphones").getByRole("listitem");
  await expect(microphones).toHaveCount(recorded.microphones.items.length);
  for (const microphone of recorded.microphones.items) {
    await expect(microphones.filter({ hasText: microphone.name })).toContainText(
      "Recording · 1 min. ago",
    );
  }
  await expect(ok.getByTestId("fleet-station-alerts")).toHaveCount(0);
  await expect(ok).not.toContainText("As of its last report");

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

test.describe("in German", () => {
  test.use({ locale: "de-DE" });

  test("the stations speak German", async ({ page }) => {
    await playBack(page, fleet);
    await page.goto("/stations");
    await expect(page).toHaveTitle("Stationen · Silvasonic Konsole");
    const silent = page.getByTestId("fleet-station").first();
    await expect(silent).toContainText("Ohne Kontakt · Letzter Kontakt: vor 3 Std.");
    await expect(silent.getByTestId("fleet-station-silent")).toHaveText(
      /^Kein Kontakt seit 5\. Dez\., 16:50$/,
    );
    await expect(silent).toContainText("Stand ihres letzten Berichts");
    await expect(page.getByTestId("alerts")).toContainText("Eine Station meldet sich nicht mehr");
  });
});
