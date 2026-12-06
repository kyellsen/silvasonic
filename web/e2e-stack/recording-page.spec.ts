// The page of a recording on the running stack: the waveform reads the
// recording's file through the gateway, as a person's browser does, draws it
// with the seeded detection marked, and a click on it plays from there; a
// recording whose files are gone says so instead. The seed
// (tests/e2e/_seed.py) wrote a recording of four seconds with a detection
// from 0.5 s to 3.5 s, and a recording whose files are gone; their ids are in
// SILVASONIC_E2E_SEED.
import { expect, test } from "@playwright/test";

interface Seed {
  recording: string;
  detection: string;
  missing_recording: string;
}

const seed = JSON.parse(process.env.SILVASONIC_E2E_SEED ?? "{}") as Partial<Seed>;

function id(key: keyof Seed): string {
  const value = seed[key];
  if (!value) throw new Error(`SILVASONIC_E2E_SEED holds no ${key}`);
  return value;
}

test("a recording's page draws its waveform from the station, and a click plays it", async ({
  page,
}) => {
  const recording = id("recording");
  // The waveform's read is a fetch of the whole processed file; the player asks as media.
  const read = page.waitForResponse(
    (response) =>
      response.url().includes(`/recordings/${recording}/audio`) &&
      response.request().resourceType() !== "media",
  );
  await page.goto(`/timeline/recordings/${recording}`);
  const answer = await read;
  expect(new URL(answer.url()).searchParams.get("stream")).toBe("processed");
  expect(answer.status()).toBe(200);
  expect(answer.headers()["content-type"]).toMatch(/^audio\/(wav|x-wav|wave)/);

  const waveform = page.getByTestId("waveform");
  await expect(waveform).toHaveAttribute("data-state", "ok");
  // The seeded detection, marked where it lies: from an eighth of the recording on.
  const stretch = waveform.locator(`[part~="region"][part~="${id("detection")}"]`);
  await expect(stretch).toHaveCount(1);
  const drawn = await waveform.getByRole("img").boundingBox();
  const marked = await stretch.boundingBox();
  if (!drawn || !marked) throw new Error("the waveform has no box");
  expect((marked.x - drawn.x) / drawn.width).toBeCloseTo(0.5 / 4, 1);
  await expect(page.getByTestId("recording-page-detections").getByRole("button")).toHaveCount(1);
  await expect(page.getByTestId("spectrogram")).toHaveAttribute("data-state", "ok");

  // At nine tenths, past the detection: the player plays the same stream from there.
  const heard = page.waitForResponse(
    (response) =>
      response.url().includes(`/recordings/${recording}/audio`) &&
      response.request().resourceType() === "media",
  );
  await page.mouse.click(drawn.x + drawn.width * 0.9, drawn.y + drawn.height / 2);
  const played = await heard;
  expect(new URL(played.url()).searchParams.get("stream")).toBe("processed");
  expect([200, 206]).toContain(played.status());
  const bar = page.getByTestId("player-bar");
  const position = bar.getByTestId("player-position");
  await expect.poll(async () => Number(await position.inputValue())).toBeGreaterThanOrEqual(0.85);
});

test("the page of a recording whose files are gone draws no waveform", async ({ page }) => {
  const recording = id("missing_recording");
  await page.goto(`/timeline/recordings/${recording}`);
  await expect(page.getByTestId("recording-page")).toContainText("Audio missing");
  await expect(page.getByTestId("waveform")).toHaveCount(0);
});
