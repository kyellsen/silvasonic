// What plays on a station: the app against the running stack (gateway,
// Station API, the seeded database and audio files), not against played
// answers. The seed (tests/e2e/_seed.py) wrote, an hour before the run, a
// recording of four seconds (raw 384 kHz, processed 48 kHz), a detection of
// it with its clip, and a recording whose files are gone; their ids are in
// SILVASONIC_E2E_SEED. The specs use the app as a person does: listen,
// seek, read the spectrogram, play the clip, meet the missing audio.
import { expect, type Page, test } from "@playwright/test";
import type { components } from "../src/lib/api/schema.d.ts";

type Schemas = components["schemas"];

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

const API = "/api/v1";
/** A week holds the seed, an hour old, whatever the time of day. */
const RANGE = "7d";

/** The play button of the player bar while it plays. */
function playing(page: Page) {
  return page.getByTestId("player-bar").getByRole("button", { name: "Pause" });
}

test("the seeded recording is the one these specs need", async ({ request }) => {
  const answer = await request.get(`${API}/recordings/${id("recording")}`);
  expect(answer.status()).toBe(200);
  const recording = (await answer.json()) as Schemas["Recording"];
  expect(recording.raw).toMatchObject({ available: true, sample_rate_hz: 384_000 });
  expect(recording.processed).toMatchObject({ available: true, sample_rate_hz: 48_000 });
});

test("a recording plays, seeks and shows its spectrogram", async ({ page }) => {
  const recording = id("recording");
  const image = page.waitForResponse((response) =>
    response.url().includes(`/recordings/${recording}/spectrogram`),
  );
  await page.goto(`/timeline?range=${RANGE}`);
  await page.locator(`[data-recording="${recording}"]`).click();
  const shown = page.getByTestId("inspector").getByTestId("recording-details");

  // The spectrogram is the station's rendering of the raw stream.
  const rendered = await image;
  expect(rendered.status()).toBe(200);
  expect(rendered.headers()["content-type"]).toBe("image/png");
  const spectrogram = shown.getByTestId("spectrogram");
  await expect(spectrogram).toHaveAttribute("data-state", "ok");
  await expect(spectrogram.getByRole("img")).toBeVisible();

  // Listening takes the processed stream, which every browser decodes.
  const audio = page.waitForResponse((response) =>
    response.url().includes(`/recordings/${recording}/audio`),
  );
  await shown.getByRole("button", { name: "Listen" }).click();
  const heard = await audio;
  expect(new URL(heard.url()).searchParams.get("stream")).toBe("processed");
  expect([200, 206]).toContain(heard.status());
  expect(heard.headers()["content-type"]).toMatch(/^audio\/(wav|x-wav|wave)/);
  expect(heard.headers()["accept-ranges"]).toBe("bytes");
  await expect(playing(page)).toBeVisible();

  // Seeking: the position slider moves the playback, and it goes on playing.
  const position = page.getByTestId("player-position");
  await expect(position).toBeEnabled();
  await position.evaluate((element: HTMLInputElement) => {
    element.value = String(Number(element.max) * 0.75);
    element.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await expect
    .poll(async () =>
      position.evaluate((element: HTMLInputElement) => Number(element.value) / Number(element.max)),
    )
    .toBeGreaterThanOrEqual(0.75);
  await expect(playing(page)).toBeVisible();
});

test("the station answers a byte range of both streams", async ({ request }) => {
  const recording = id("recording");
  for (const stream of ["processed", "raw"] as const) {
    const whole = await request.get(`${API}/recordings/${recording}/audio`, {
      params: { stream },
    });
    expect(whole.status()).toBe(200);
    const size = (await whole.body()).length;
    const part = await request.get(`${API}/recordings/${recording}/audio`, {
      params: { stream },
      headers: { Range: "bytes=1000-1999" },
    });
    expect(part.status()).toBe(206);
    expect(part.headers()["content-range"]).toBe(`bytes 1000-1999/${size}`);
    expect((await part.body()).length).toBe(1000);
  }
});

test("a detection plays its clip", async ({ page }) => {
  const detection = id("detection");
  await page.goto(`/?range=${RANGE}`);
  await page.getByTestId("latest-detections").locator(`[data-detection="${detection}"]`).click();
  const clip = page.waitForResponse((response) =>
    response.url().includes(`/detections/${detection}/clip`),
  );
  await page.getByTestId("inspector").getByRole("button", { name: "Play clip" }).click();
  const heard = await clip;
  expect([200, 206]).toContain(heard.status());
  expect(heard.headers()["content-type"]).toMatch(/^audio\//);
  await expect(playing(page)).toBeVisible();
});

test("a recording whose files are gone says so, and its audio is gone", async ({
  page,
  request,
}) => {
  const recording = id("missing_recording");
  // Found missing, it is a deleted recording: Storage lists it, the Timeline does not.
  await page.goto("/station/storage");
  const row = page.getByTestId("deleted-recordings").locator(`[data-recording="${recording}"]`);
  // The deletion log names why it was deleted; the inspector says the audio is missing.
  await expect(row).toContainText("Missing on disk");
  await row.click();
  const shown = page.getByTestId("inspector").getByTestId("recording-details");
  await expect(shown).toContainText("Audio missing");
  await expect(shown.getByRole("button", { name: "Listen" })).toHaveCount(0);

  const gone = await request.get(`${API}/recordings/${recording}/audio`, {
    params: { stream: "raw" },
  });
  expect(gone.status()).toBe(410);
  expect(((await gone.json()) as { code: string }).code).toBe("media_unavailable");
});
