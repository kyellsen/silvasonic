// The one build in front of a station and in front of a fleet server
// (ADR-0047 §2.7): `GET /info` decides at the start. A fleet server gets a
// note until the Console's pages exist, and none of the station's reads; a
// station, and a server whose `/info` does not answer, get the Station app.
import { expect, test } from "@playwright/test";
import { playBack, recorded } from "./api.ts";

/** The station's reads that a fleet server does not serve. */
const STATION_READS = ["/api/v1/station", "/api/v1/microphones", "/api/v1/station/status"];

test("a fleet server gets a note and none of the station's reads", async ({ page }) => {
  await playBack(page, { "/info": { ...recorded.info, capabilities: ["fleet"] } });
  const asked: string[] = [];
  page.on("request", (request) => asked.push(new URL(request.url()).pathname));
  await page.goto("/");
  await expect(page.getByTestId("fleet-pending")).toContainText("This address is a fleet server");
  await expect(page.getByRole("navigation")).toHaveCount(0);
  // Longer than a refresh of the shell would wait to read again.
  await page.waitForTimeout(1_000);
  expect(asked.filter((path) => STATION_READS.includes(path))).toEqual([]);
  expect(asked.filter((path) => path === "/api/v1/info")).toHaveLength(1);
});

test("a station gets the Station app, and its /info is read once", async ({ page }) => {
  await playBack(page);
  const infos: string[] = [];
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === "/api/v1/info") infos.push(request.url());
  });
  await page.goto("/station");
  await expect(page.getByTestId("fleet-pending")).toHaveCount(0);
  await expect(page.getByTestId("station-identity-line")).toContainText(recorded.station.name);
  expect(infos).toHaveLength(1);
});

test("a server whose /info does not answer is taken for a station", async ({ page }) => {
  await playBack(page);
  await page.route("**/api/v1/info", (route) => route.abort());
  await page.goto("/station");
  await expect(page.getByTestId("fleet-pending")).toHaveCount(0);
  await expect(page.getByTestId("station-identity-line")).toContainText(recorded.station.name);
});

test("a slow /info gets a quiet loading state until it answers", async ({ page }) => {
  await playBack(page);
  await page.route("**/api/v1/info", async (route) => {
    await new Promise((resolve) => setTimeout(resolve, 1_500));
    await route.fulfill({ json: { ...recorded.info, capabilities: ["fleet"] } });
  });
  await page.goto("/");
  await expect(page.getByTestId("start-loading")).toContainText("Loading");
  await expect(page.getByTestId("fleet-pending")).toBeVisible();
  await expect(page.getByTestId("start-loading")).toHaveCount(0);
});
